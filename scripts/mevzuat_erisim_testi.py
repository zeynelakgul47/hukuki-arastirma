"""Mevzuat erişim testi (salt okunur): sınav sorularının doğru şıkkı kanunda bulunabiliyor mu?

Çalıştırma (hukuki-arastirma klasöründen):
    .venv\\Scripts\\python.exe -X utf8 scripts\\mevzuat_erisim_testi.py [SORU_DOSYASI]

1) Her soruda tek bir kanun adı/numarası geçiyorsa kanun eşlenir (belirsiz sorular dışarıda kalır).
2) Kanunun tam metni `mevzuat_getir` ile bir kez çekilip önbelleğe alınır (resmî site, ≥1,1 sn aralık).
3) Doğru şıkkın içerik sözcükleri kanun metninde bir pencerede yeterince örtüşüyorsa o soru "zemin gerçeği var" sayılır
   (parafraz, "hangisi değildir" soruları ve değişen kanun kendiliğinden elenir).
4) İki ifade biçimiyle `mevzuat_icinde_ara` çalıştırılır (uygulamanın kendi MCP istemcisiyle, istemcinin gördüğü biçim):
   - G (kanun ifadesi): zemin gerçeği penceresinden alınan ardışık 2-3 sözcük (aracın mekaniğini ve 25 pasaj sınırını sınar);
   - S (soru ifadesi): sorudaki/şıktaki yazımıyla 2 sözcük (Türkçe ek/yazım toleransını sınar).
   Sonuç: bulundu / kesildi (truncated, hedef ilk pasajlarda yok) / kacirildi / hata.
Kod, veri ve sunucu değişmez.
"""

from __future__ import annotations

import asyncio
import json
import re
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path

from fastmcp import Client

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from hukuki_mcp.server import app  # noqa: E402

DEFAULT_FILE = ROOT.parent / "osym_legal_questions.json"
CACHE_DIR = ROOT / "data" / "denetim" / "mevzuat-onbellek"
OUT = ROOT / "data" / "denetim" / "mevzuat-erisim-20261108.json"
PAUSE_S = 1.1
COVER_GROUND = 0.75  # doğru şıkkın kök sözcüklerinin kanun penceresinde örtüşme eşiği
COVER_HIT = 0.6  # aracın döndürdüğü pasajda doğru şık kökleri örtüşme eşiği

LAWS = {
    "6098": r"Türk Borçlar|Borçlar Kanunu|TBK",
    "4721": r"Türk Medeni|Medeni Kanun|TMK",
    "6102": r"Türk Ticaret|Ticaret Kanunu|TTK",
    "6100": r"Hukuk Muhakemeleri|HMK",
    "5271": r"Ceza Muhakemesi|CMK",
    "5237": r"Türk Ceza Kanunu|TCK",
    "2004": r"İcra ve İflas|İİK",
    "2577": r"İdari Yargılama Usulü|İYUK",
    "1136": r"Avukatlık Kanunu",
    "7201": r"Tebligat Kanunu",
    "492": r"Harçlar Kanunu",
    "1512": r"Noterlik Kanunu",
    "213": r"Vergi Usul",
    "4857": r"İş Kanunu",
    "5326": r"Kabahatler",
    "657": r"Devlet Memurları",
    "2575": r"Danıştay Kanunu",
    "2576": r"Hâkimler ve Savcılar|Hakimler ve Savcılar",
    "5018": r"Kamu Malî Yönetimi|Kamu Mali Yönetimi",
}
STOP = set(
    "ve veya ile için ise gibi daha çok en bir bu şu o de da ki mi mı mu mü ya göre kadar sonra önce olan olarak olması "
    "olmaz olur olduğu olmak halde hâlde hallerde halinde durumda bakımından ilişkin ilgili aşağıdaki aşağıdakilerden "
    "hangisi hangisidir değildir doğrudur yanlıştır kanun kanunu kanunun sayılı madde maddesi maddeye tarafından "
    "ancak yalnız yalnızca herhangi hiçbir tüm her".split()
)
_TR = str.maketrans({"I": "ı", "İ": "i"})


def norm(text: str) -> str:
    return re.sub(r"[^\wçğıöşü]+", " ", text.translate(_TR).lower().replace("i̇", "i")).strip()


def words(text: str) -> list[str]:
    return norm(text).split()


def stem(word: str) -> str:
    return word[:5]  # Türkçe ek toleransı için kaba kök


def content_stems(text: str) -> list[str]:
    return [stem(w) for w in words(text) if len(w) >= 4 and w not in STOP]


def law_of(q: dict) -> str | None:
    blob = q["question"] + " " + " ".join(q["options"].values())
    found = set(re.findall(r"(\d{3,4}) sayılı", blob))
    for num, pattern in LAWS.items():
        if re.search(pattern, blob):
            found.add(num)
    found &= set(LAWS)
    return next(iter(found)) if len(found) == 1 else None


async def fetch_law(client: Client, no: str, log: list) -> str | None:
    path = CACHE_DIR / f"{no}.txt"
    if path.exists():
        return path.read_text(encoding="utf-8")
    ara = await call_json(client, "mevzuat_ara", {"mevzuat_no": no, "mevzuat_tur": "KANUN"})
    docs = [d for d in (ara or {}).get("documents", []) if str(d.get("mevzuat_no")) == no and d.get("mukerrer") != "EVET"]
    if not docs:
        log.append(f"{no}: kanun bulunamadı (mevzuat_ara)")
        return None
    mid, page, parts = str(docs[0]["mevzuat_id"]), 1, []
    while True:
        await asyncio.sleep(PAUSE_S)
        g = await call_json(client, "mevzuat_getir", {"mevzuat_id": mid, "page": page, "page_size": 20000})
        if not g or not g.get("text"):
            log.append(f"{no}: sayfa {page} alınamadı")
            return None
        parts.append(g["text"])
        if not g.get("has_more"):
            break
        page += 1
    text = "".join(parts)
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return text


async def call_json(client: Client, name: str, args: dict):
    try:
        res = await client.call_tool(name, args, raise_on_error=False)
    except Exception:  # noqa: BLE001
        return None
    for c in res.content:
        try:
            return json.loads(getattr(c, "text", ""))
        except ValueError:
            continue
    return None


def locate(law_words: list[str], law_stems: list[str], answer_stems: set[str], rare: dict[str, int]):
    """Doğru şıkkın köklerini en çok kapsayan kanun penceresi: (örtüşme, başlangıç, bitiş) ya da None."""
    if len(answer_stems) < 3:
        return None
    anchors_tok = sorted(answer_stems, key=lambda s: rare.get(s, 10**9))[:2]
    width = max(40, len(answer_stems) * 4)
    positions: set[int] = set()
    index = defaultdict(list)
    for i, s in enumerate(law_stems):
        index[s].append(i)
    for tok in anchors_tok:
        for i in index.get(tok, [])[:400]:
            positions.add(i)
    best = (0.0, 0, 0)
    for i in positions:
        a, b = max(0, i - width // 2), min(len(law_stems), i + width // 2)
        cover = len(answer_stems & set(law_stems[a:b])) / len(answer_stems)
        if cover > best[0]:
            best = (cover, a, b)
    return best if best[0] >= COVER_GROUND else None


def phrase_from(window_words: list[str], rare: dict[str, int], size: int) -> str | None:
    """Pencerede en seyrek köke sahip ardışık `size` sözcük (kanun metnindeki yazımıyla)."""
    best, best_score = None, 10**9
    for i in range(len(window_words) - size + 1):
        chunk = window_words[i : i + size]
        if any(len(w) < 3 or w in STOP for w in chunk):
            continue
        score = sum(rare.get(stem(w), 10**6) for w in chunk)
        if score < best_score:
            best, best_score = " ".join(chunk), score
    return best


def question_phrase(q: dict, rare: dict[str, int]) -> str | None:
    """Sorudaki/doğru şıktaki yazımıyla ardışık 2 sözcük (kullanıcının yazacağı gibi)."""
    text = q["options"][q["answer"]] + " " + q["question"]
    return phrase_from(words(text), rare, 2)


def classify(resp: dict | None, answer_stems: set[str]):
    if not resp or resp.get("error_message") or "hits" not in resp:
        return "hata", 0, 0
    hits = resp.get("hits") or []
    best = max((len(answer_stems & set(content_stems(h.get("text", "")))) / max(1, len(answer_stems)) for h in hits), default=0.0)
    if best >= COVER_HIT:
        return "bulundu", len(hits), len(json.dumps(hits, ensure_ascii=False))
    return ("kesildi" if resp.get("truncated") else "kacirildi"), len(hits), len(json.dumps(hits, ensure_ascii=False))


async def main(path: Path) -> None:
    questions = json.loads(path.read_text(encoding="utf-8"))
    log: list[str] = []
    started = time.time()
    by_law: dict[str, list[dict]] = defaultdict(list)
    belirsiz_kanun = 0
    for q in questions:
        no = law_of(q)
        if no:
            by_law[no].append(q)
        else:
            belirsiz_kanun += 1
    report: dict = {"soru": len(questions), "kanun_belirsiz": belirsiz_kanun, "kanunlar": {}, "sorular": []}
    counts: Counter = Counter()
    async with Client(app) as client:
        for no, qs in sorted(by_law.items(), key=lambda kv: -len(kv[1])):
            text = await fetch_law(client, no, log)
            summary = Counter(eslenen=len(qs))
            if text is None:
                summary["kanun_alinamadi"] = len(qs)
                report["kanunlar"][no] = dict(summary)
                counts["kanun_alinamadi"] += len(qs)
                continue
            law_words = words(text)
            law_stems = [stem(w) for w in law_words]
            df = Counter(law_stems)
            # mevzuat_ara'dan kimlik (mevzuat_icinde_ara için)
            ara = await call_json(client, "mevzuat_ara", {"mevzuat_no": no, "mevzuat_tur": "KANUN"})
            await asyncio.sleep(PAUSE_S)
            docs = [d for d in (ara or {}).get("documents", []) if str(d.get("mevzuat_no")) == no and d.get("mukerrer") != "EVET"]
            mid = str(docs[0]["mevzuat_id"]) if docs else None
            for q in qs:
                ans_text = q["options"][q["answer"]]
                a_stems = set(content_stems(ans_text))
                found = locate(law_words, law_stems, a_stems, df)
                row = {"id": q["id"], "kanun": no, "dogru_sik": q["answer"], "zemin_gercegi": bool(found)}
                if not found:
                    summary["zemin_gercegi_yok"] += 1
                    counts["zemin_gercegi_yok"] += 1
                    report["sorular"].append(row)
                    continue
                summary["zemin_gercegi_var"] += 1
                _, a, b = found
                g_phrase = phrase_from(law_words[a:b], df, 3) or phrase_from(law_words[a:b], df, 2)
                s_phrase = question_phrase(q, df)
                row["pencere_kelime"] = [a, b]
                for tag, phrase in (("G", g_phrase), ("S", s_phrase)):
                    if not phrase or not mid:
                        row[tag] = {"ifade": phrase, "sonuc": "ifade_yok"}
                        summary[f"{tag}_ifade_yok"] += 1
                        continue
                    await asyncio.sleep(PAUSE_S)
                    resp = await call_json(client, "mevzuat_icinde_ara", {"mevzuat_id": mid, "keyword": phrase})
                    outcome, n_hits, chars = classify(resp, a_stems)
                    row[tag] = {
                        "ifade": phrase,
                        "sonuc": outcome,
                        "hit": n_hits,
                        "eslesme_sayisi": (resp or {}).get("match_count"),
                        "kesildi": bool((resp or {}).get("truncated")),
                        "hit_karakter": chars,
                    }
                    summary[f"{tag}_{outcome}"] += 1
                    counts[f"{tag}_{outcome}"] += 1
                report["sorular"].append(row)
            report["kanunlar"][no] = dict(summary)
    report["toplam"] = dict(counts)
    report["istek_suresi_sn"] = round(time.time() - started)
    report["notlar"] = log
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")

    total_ground = sum(v.get("zemin_gercegi_var", 0) for v in report["kanunlar"].values())
    print(f"Soru {len(questions)} | tek kanun eşleşen {len(questions) - belirsiz_kanun} | kanun belirsiz {belirsiz_kanun}")
    print(f"Zemin gerçeği var: {total_ground} | yok (parafraz/değil sorusu/değişen kanun): {counts['zemin_gercegi_yok']} | kanun alınamadı: {counts['kanun_alinamadi']}")
    for tag, label in (("G", "kanun ifadesiyle"), ("S", "soru ifadesiyle")):
        print(
            f"{label:18s} bulundu {counts[tag + '_bulundu']:>3} | kesildi {counts[tag + '_kesildi']:>3} | kaçırıldı {counts[tag + '_kacirildi']:>3} | hata {counts[tag + '_hata']:>2}"
        )
    for no, v in report["kanunlar"].items():
        print(" ", no, dict(v))
    if log:
        print("Notlar:", log)
    print("Kayıt:", OUT)


if __name__ == "__main__":
    asyncio.run(main(Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_FILE))

"""Kararın atıf yaptığı maddelerde karar tarihinden sonraki değişiklik izleri (yalnız uyarı).

Kaynak: güncel konsolide madde metnindeki değişiklik notları (mevzuat.gov.tr / Bedesten). Üç biçim kabul edilir:
satır içi "(Değişik: 10/9/2014-6552/2 md.)", dipnot "[16] 14/4/2020 tarihli ve 7242 sayılı Kanunun 10 uncu maddesiyle"
ve AYM dipnotu "[15] Anayasa Mahkemesi'nin 8/10/2015 tarihli ... Kararı ile". Madde gövdesinde geçen başka kanun
tarihleri ("20/2/1930 tarihli ve 1567 sayılı ...") değişiklik sayılmaz. Tarih, değiştiren düzenlemenin/AYM kararının
tarihidir; yürürlük tarihi farklı olabilir. Hiçbir zaman "madde değişmedi" hükmü kurulmaz.
"""

from __future__ import annotations

import re
import time
from datetime import date

from .query import tr_lower

# Bir çağrıda denetlenecek en çok madde (her madde ~3 Bedesten isteği; kota canlı aramayla ortak).
MAX_ARTICLES = 5
CACHE_TTL_S = 24 * 3600
# ictihat_getir içinde kontrolün toplam süresi; aşılırsa karar metni yine döner.
CHECK_TIMEOUT_S = 60

_DATE = r"(\d{1,2})[/.](\d{1,2})[/.](\d{4})"
# "(Ek: 3/10/2016 – KHK-676/75 md.; Aynen kabul: 1/2/2018-7070/61 md.)" gibi notların içindeki bütün tarihler alınır.
_INLINE = re.compile(
    r"\(\s*(?:Değişik|Ek|Mülga|İptal|Yeniden düzenleme)[^():]{0,80}:[^()]{0,300}\)",
    re.IGNORECASE,
)
_DATE_RE = re.compile(_DATE)
# KHK hükmünün kanunla "Aynen kabul" tarihi metni değiştirmez ("Değiştirilerek kabul" değiştirir).
_UNCHANGED_ACCEPT = re.compile(r"aynen\s+kabul\s*:?\s*$", re.IGNORECASE)
_FOOTNOTE = re.compile(
    r"\[\d{1,3}\]\s*" + _DATE + r"\s+tarihli\s+ve\s+([^\s]{1,20})\s+sayılı\s+([^\[]{0,160})"
)
# Dipnot bir değişiklik kaydı olmalı ("... Kanunun 10 uncu maddesiyle"); gövdede dipnot işaretinden sonra gelen
# "5/12/1995 tarihli ve 4140 sayılı Kanun" gibi atıflar sayılmaz.
_FOOTNOTE_VERB = re.compile(
    r"madde\w*\s*(?:yle|ile)\b|\b(?:Kanunla|Kanun\s+ile|KHK\s+ile|Kararname\s*(?:ile|yle))\b", re.IGNORECASE
)
_FOOTNOTE_AYM = re.compile(
    r"\[\d{1,3}\][^\[\]]{0,80}?Anayasa\s+Mahkemesi\S*\s+" + _DATE + r"\s+tarihli([^\[]{0,160})", re.IGNORECASE
)

_cache: dict[tuple, tuple[float, dict]] = {}  # (kanun no, madde, mevzuat_id) -> madde sonucu
_laws: dict[str, tuple[float, list]] = {}  # kanun no -> mevzuat_ara kayıtları
CACHE_MAX = 2000


def _iso(day: str, month: str, year: str) -> str | None:
    try:
        return date(int(year), int(month), int(day)).isoformat()
    except ValueError:
        return None


def amendment_traces(text: str) -> list[dict]:
    """Madde metnindeki değişiklik izleri: [{tarih, tur, iz}] (tarih ISO; tekrarlar ayıklanır, tarihe göre sıralı)."""
    found: dict[tuple[str, str], dict] = {}

    def add(day, month, year, kind, snippet):
        iso = _iso(day, month, year)
        if iso:
            # Aynı AYM kararı/değişiklik hem satır içi notta hem dipnotta geçebilir: tarih+tür başına bir iz.
            found.setdefault((iso, kind), {"tarih": iso, "tur": kind, "iz": " ".join(snippet.split())[:200]})

    for m in _INLINE.finditer(text):
        note = m.group(0)
        kind = "aym" if re.search(r"Anayasa\s+Mahkemesi", note, re.IGNORECASE) else "not"
        for d in _DATE_RE.finditer(note):
            unchanged = _UNCHANGED_ACCEPT.search(note[max(0, d.start() - 20) : d.start()])
            add(d.group(1), d.group(2), d.group(3), "aynen_kabul" if unchanged else kind, note)
    for m in _FOOTNOTE.finditer(text):
        if _FOOTNOTE_VERB.search(m.group(0)):
            add(m.group(1), m.group(2), m.group(3), "dipnot", m.group(0))
    for m in _FOOTNOTE_AYM.finditer(text):
        add(m.group(1), m.group(2), m.group(3), "aym", m.group(0))
    return sorted(found.values(), key=lambda t: t["tarih"])


def _split(atif: str) -> tuple[str, str] | None:
    law, _, article = str(atif).partition("/")
    law, article = law.strip(), article.strip()
    return (law, article) if law.isdigit() and article else None


def _fold(value: str) -> str:
    return " ".join(tr_lower(value or "").replace("ı", "i").split())


async def check_article(call, law: str, article: str, context: str = "") -> dict:
    """Tek madde: kanunu ve maddeyi bulur, güncel metindeki değişiklik izlerini döndürür (karar tarihine göre değil).
    Aynı numaralı birden çok yürürlükteki kanun varsa (ör. 657), adı `context` (karar metni) içinde geçen tek aday seçilir."""
    cached = _laws.get(law)
    if cached and time.monotonic() - cached[0] < CACHE_TTL_S:
        docs = cached[1]
    else:
        found = await call("mevzuat_ara", {"mevzuat_no": law, "mevzuat_tur": "KANUN,MULGA", "page_size": 10})
        if not isinstance(found, dict) or found.get("error") or found.get("error_message"):
            raise RuntimeError("mevzuat_ara")  # geçici hata (429, zaman aşımı) önbelleğe yazılmaz
        docs = [d for d in found.get("documents") or [] if str(d.get("mevzuat_no")) == law]
        _store(_laws, law, docs)

    def kind(d):
        return (d.get("mevzuat_tur") or {}).get("name")

    # Yürürlükteki kanunun yanında "... yürürlükten kaldırılmış hükümleri" MULGA kaydı da döner (TCK, İİK, TMK).
    laws = [d for d in docs if kind(d) == "KANUN"]
    if len(laws) > 1 and context:
        folded = _fold(context)
        named = [d for d in laws if d.get("mevzuat_adi") and _fold(d["mevzuat_adi"]) in folded]
        if len(named) == 1:
            laws = named
    key = (law, article, str(laws[0].get("mevzuat_id")) if len(laws) == 1 else "")
    cached = _cache.get(key)
    if cached and time.monotonic() - cached[0] < CACHE_TTL_S:
        return cached[1]
    if len(laws) > 1:
        result = {"durum": "kanun_belirsiz", "adaylar": [d.get("mevzuat_adi") for d in laws][:5]}
    elif not laws:
        repealed = [d for d in docs if kind(d) == "MULGA"]
        result = (
            {"durum": "kanun_mulga", "kanun": repealed[0].get("mevzuat_adi")} if len(repealed) == 1
            else {"durum": "kanun_bulunamadi"} if not repealed
            else {"durum": "kanun_belirsiz", "adaylar": [d.get("mevzuat_adi") for d in repealed][:5]}
        )
    else:
        doc = laws[0]
        outline = await call("mevzuat_outline", {"mevzuat_id": str(doc["mevzuat_id"]), "madde_no": article})
        if not isinstance(outline, dict) or outline.get("error") or outline.get("source_status") not in (None, "available"):
            raise RuntimeError("mevzuat_outline")
        exact = [c for c in outline.get("candidates") or []
                 if c.get("match_confidence") == "exact_source_number" and c.get("madde_type") == "normal"]
        if not exact and (outline.get("scan_complete") is not True or outline.get("match_status") != "not_found"):
            raise RuntimeError("mevzuat_outline_eksik_tarama")  # eksik taramada "bulunamadı" denmez
        if len(exact) != 1:
            result = {"durum": "madde_bulunamadi" if not exact else "madde_belirsiz", "kanun": doc.get("mevzuat_adi")}
        else:
            body = await call("mevzuat_madde_getir", {"madde_id": exact[0]["madde_id"], "page_size": 20000})
            text = (body or {}).get("text") or "" if isinstance(body, dict) else ""
            if not text:
                raise RuntimeError("mevzuat_madde_getir")
            else:
                result = {
                    "durum": "metin_okundu",
                    "kanun": doc.get("mevzuat_adi"),
                    "madde_id": exact[0]["madde_id"],
                    "izler": amendment_traces(text),
                    "metin_eksik": bool(body.get("has_more")),
                }
    _store(_cache, key, result)
    return result


def _store(cache: dict, key, value) -> None:
    if len(cache) >= CACHE_MAX:
        cache.clear()
    cache[key] = (time.monotonic(), value)


async def decision_check(call, mevzuat_atif, karar_tarihi, text: str = "") -> dict:
    """Karar için uyarı özeti. `call(tool, args)` iç mevzuat araçlarını çağırır (hata → kontrol_edilemedi)."""
    note = (
        "Yalnız uyarıdır: güncel madde metnindeki değişiklik notlarından çıkarılır. Tarih değiştiren düzenlemenin/AYM "
        "kararının tarihidir, yürürlük tarihi farklı olabilir; uyuşmazlığa olay tarihindeki metin uygulanır ve geçiş "
        "hükümleri ayrıca incelenmelidir. İz bulunmaması maddenin değişmediğini kanıtlamaz. Atıf listesi karar metninden "
        "otomatik çıkarılmıştır; kararın o maddeyi uyguladığı anlamına gelmeyebilir."
    )
    try:
        karar_tarihi = date.fromisoformat(str(karar_tarihi or "")[:10]).isoformat()
    except ValueError:
        return {"durum": "kontrol_edilemedi", "neden": "karar_tarihi_yok", "not": note}
    pairs = [p for p in dict.fromkeys(_split(a) for a in (mevzuat_atif or [])) if p]
    if not pairs:
        return {"durum": "kontrol_edilemedi", "neden": "atif_listesi_yok",
                "not": "Bu kayıtta otomatik çıkarılmış madde atfı yok; metindeki atıfları mevzuat araçlarıyla elle denetleyin."}
    rows, after_total, unread, incomplete = [], 0, [], False
    for law, article in pairs[:MAX_ARTICLES]:
        try:
            info = await check_article(call, law, article, text)
        except Exception as exc:  # noqa: BLE001 - tek maddenin hatası diğerlerini durdurmasın
            info = {"durum": "kontrol_edilemedi", "hata": type(exc).__name__}
        row = {"atif": f"{law}/{article}", **{k: v for k, v in info.items() if k not in ("izler", "metin_eksik")}}
        if info.get("durum") == "metin_okundu":
            # Karar günü yapılan değişiklik de bildirilir (>=); "Aynen kabul" metni değiştirmez.
            after = [t for t in info["izler"] if t["tarih"] >= karar_tarihi and t["tur"] != "aynen_kabul"]
            after_total += len(after)
            row["durum"] = "karar_sonrasi_degisiklik_izi" if after else "karar_sonrasi_iz_bulunamadi"
            row["karar_sonrasi"] = after
            row["onceki_iz_sayisi"] = sum(1 for t in info["izler"] if t["tarih"] < karar_tarihi)
            if info.get("metin_eksik"):
                incomplete = True
                row["not"] = "Madde metni sayfalı; yalnız ilk sayfa tarandı (madde sonundaki dipnotlar kaçmış olabilir)."
        elif info.get("durum") == "kanun_mulga":
            row["not"] = ("Kanun tümüyle yürürlükten kalkmış. Kalkış tarihi bu yanıtta yok: karar tarihinden önce mi "
                          "sonra mı olduğunu ve yerine gelen düzenlemeyi kontrol edin.")
        else:
            unread.append(row["atif"])
        rows.append(row)
    read = [r for r in rows if r["durum"].startswith("karar_sonrasi")]
    skipped = [f"{l}/{a}" for l, a in pairs[MAX_ARTICLES:]]
    if after_total or any(r["durum"] == "kanun_mulga" for r in rows):
        status = "uyari"  # mülga kanuna atıf da uyarıdır: eski karar güncel hukuku yansıtmayabilir
    elif not read:
        status = "kontrol_edilemedi"
    else:
        status = "iz_bulunamadi"
    return {
        "durum": status,
        "karar_tarihi": karar_tarihi,
        "partial": bool(unread or incomplete or skipped),
        "maddeler": rows,
        **({"okunamayan_atif": unread} if unread else {}),
        **({"denetlenmeyen_atif": skipped} if skipped else {}),
        "not": note,
    }

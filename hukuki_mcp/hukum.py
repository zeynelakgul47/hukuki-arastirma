"""Karar sonundaki hüküm fıkrasını kural tabanlı çıkarır (Ek 3 / D1 taslağı; HENÜZ ÇIKTIYA BAĞLI DEĞİL).

İlke: tahmin yok. Yalnız metnin son 2500 karakterinde, "karar verildi/oybirliği/oyçokluğu" gibi açık bir bitiş
ifadesi varsa hüküm cümleleri alınır; sınıf yalnız bu pasajdaki açık fiilden (onanmasına, bozulmasına, kabulüne…) çıkar.
Birden çok farklı hüküm fiili varsa sınıf `karma`; hiçbiri yoksa sınıf verilmez (alan hiç konmaz). Karşı oy bölümü
hüküm sayılmaz. Türkçe büyük/küçük harf katlaması `tr_lower` ile yapılır (düz `.lower()` kullanılmaz).

Sınıf sözlüğü ve sabit not `docs/hukum-taslak.md`'de kullanıcıya onaylatılır; onaydan önce araç çıktısına eklenmez.
"""

from __future__ import annotations

import re
from typing import Any

from .query import tr_lower

TAIL = 2500
PASSAGE_MAX = 1800
NOT = "Hüküm fıkrası kural tabanlı çıkarılmıştır; bozma/onama nedeni için gerekçeyi okuyun."

# Karşı oy / muhalefet bölümü hükümden sonra gelir; hüküm sayılmaz (küçük harfe katlanmış metinde aranır).
_DISSENT = re.compile(r"karşı\s+oy|azlıkta\s+kalan|muhalefet\s+şerhi|karşı\s+oy\s+yazısı|karşı\s+görüş")
# Hükmün bittiği, açık bitiş ifadesi.
_END = re.compile(
    r"(?:karar\s+verildi|karar\s+verilmiştir|oy\s*birli[ğg]i|oy\s*çoklu[ğg]u|okunup\s+usulen\s+anlatıldı|okundu\s+anlatıldı"
    r"|karar\s+verilmiş\s+olup|kesin\s+olarak\s+karar)"
)
# Hüküm başlığı (aralıklı yazımlar dahil: "S O N U Ç", "H Ü K Ü M").
_HEAD = re.compile(  # BÜYÜK HARFLİ başlıklar (orijinal metinde aranır): "SONUÇ:", "S O N U Ç:", "HÜKÜM:", "KARAR SONUCU :", "V. KARAR"
    r"(?:^|\s)(?:S\s?O\s?N\s?U\s?Ç(?:\s+VE\s+KARAR)?|H\s?Ü\s?K\s?Ü\s?M|KARAR\s+SONUCU|(?:[IVX]+\s*[-.]\s*)?(?:KARAR|SONUÇ))"
    r"(?:\s*:|\s*\n|(?=\s+Açıklanan))"
)

_O = r"(?:\w+\s+){0,6}?"  # araya girebilen kısa sözcükler


def _caps(orig: str, end: int) -> bool:
    """`end` konumunda biten sözcük büyük harfle mi yazılmış (≥3 harf, %80)? Hüküm fiilleri Yargıtay/Danıştay/AYM'de
    büyük harfledir ("ONANMASINA", "REDDİNE"); gerekçedeki küçük harfli aynı ifadeler hüküm sayılmaz."""
    s, e = end, end
    while s > 0 and orig[s - 1].isalpha():
        s -= 1
    while e < len(orig) and orig[e].isalpha():
        e += 1
    word = orig[s:e]
    return len(word) >= 3 and sum(c.isupper() for c in word) / len(word) >= 0.8


def _flags(p: str, orig: str | None = None) -> set[str]:
    """Pasajdaki açık hüküm fiilleri (p: tr_lower ile katlanmış, uzunluğu orijinalle aynı).
    `orig` verilirse (Yargıtay/Danıştay/AYM) fiil sözcüğü orijinalde BÜYÜK harfle yazılmış olmalıdır; verilmezse (BAM/ilk derece
    gibi büyük harf kullanımının tutarsız olduğu metinler) küçük harf de kabul edilir."""
    f: set[str] = set()

    def has(rx: str, lenient_only: bool = False) -> bool:
        if lenient_only and orig is not None:
            return False  # bu kalıp yalnız büyük harf kullanımının tutarsız olduğu metinlerde (BAM/ilk derece) aranır
        return any(orig is None or _caps(orig, m.end()) for m in re.finditer(rx, p))

    kd = r"karar\s+düzeltme\w*\s+(?:\w+\s+){0,4}?(?:istem|talep|dilekçe)\w*\s+" + _O
    if has(kd + r"red"):
        f.add("karar_duzeltme_ret")
    if has(kd + r"kabul"):
        f.add("karar_duzeltme_kabul")
    onama = has(r"onanmasına|onanarak")  # "onanmasını/bozulmasını gerektirecek" gerekçe kalıbı sayılmaz
    bozma = has(r"bozulmasına|bozularak")
    if has(r"düzelt\w*\s+" + _O + r"onanmasına"):
        f.add("duzelterek_onama")
    elif onama:
        f.add("onama")
    if bozma:
        # "kısmen uygun olarak … BOZULMASINA" tebliğnameye uyumu anlatır; yalnız doğrudan "kısmen bozulmasına/onanmasına" kısmi hükümdür.
        f.add("kismen_bozma" if has(r"kısmen\s+(?:bozulmasına|onanmasına)") else "bozma")
    if has(r"temyiz\s+(?:istem|istek|dilekçe|itiraz|başvuru)\w*\s+" + _O + r"(?:reddi|reddine|incelenmeksizin|esastan\s+red)"):
        f.add("temyiz_ret")
    if has(r"istinaf\s+(?:başvuru|istem|istek|kanun\s+yolu)\w*\s+" + _O + r"(?:esastan\s+)?reddine") or has(r"esastan\s+reddine", True):
        f.add("istinaf_esastan_ret")
    if has(r"kaldırılmas") and has(r"istinaf\s+(?:başvuru|istem|kanun\s+yolu)\w*\s+" + _O + r"kabul|yeniden\s+(?:görülmek|hüküm|karar)"):
        f.add("istinaf_kabul_kaldirma")
    if has(r"(?:dava(?:nın|nin)?|talebin)\s+kısmen\s+kabul"):
        f.add("kismen_kabul")
    elif has(r"davanın\s+(?:\w+\s+){0,3}?kabul"):
        f.add("dava_kabul")
    if has(r"davanın\s+(?:\w+\s+){0,3}?reddine"):
        f.add("ret")
    if has(r"ihlal\s+edilmediğine"):
        f.add("ihlal_yok")
    elif has(r"ihlal\s+edildiğine"):
        f.add("ihlal")
    if has(r"kabul\s+edilemez\s+olduğuna"):
        f.add("kabul_edilemez")
    if has(r"iptaline|iptal\s+edilmesine"):
        f.add("iptal")
    if has(r"itirazın\s+reddine|itiraz\s+(?:başvurusunun\s+)?reddine|iptal\s+(?:talebinin|isteminin)\s+reddine"):
        f.add("itiraz_ret")
    if has(r"yürütmenin\s+durdurulması\s+(?:isteminin\s+)?kabul"):
        f.add("yd_kabul")
    if has(r"yürütmenin\s+durdurulması\s+(?:isteminin\s+)?red"):
        f.add("yd_ret")
    
    return f


def _resolve(flags: set[str], p: str, kurul: bool) -> str | None:
    if not flags:
        return None
    if "karar_duzeltme_ret" in flags or "karar_duzeltme_kabul" in flags:
        kd = flags & {"karar_duzeltme_ret", "karar_duzeltme_kabul"}
        return next(iter(kd)) if len(kd) == 1 else "karma"
    flags = set(flags)
    if flags & {"onama", "duzelterek_onama", "bozma", "kismen_bozma", "temyiz_ret", "istinaf_esastan_ret", "istinaf_kabul_kaldirma"}:
        # Üst derece hükmü: karara konu alt derece sonucu ("iptaline ilişkin kararın onanmasına") ayrı hüküm sayılmaz.
        flags -= {"iptal", "ret", "dava_kabul", "kismen_kabul", "itiraz_ret", "yd_kabul", "yd_ret"}
    if "temyiz_ret" in flags and flags & {"onama", "duzelterek_onama"}:
        flags.discard("temyiz_ret")  # "temyiz isteminin reddi ile … onanmasına": tek hüküm
    if flags >= {"onama", "bozma"} or flags >= {"onama", "kismen_bozma"}:
        flags = (flags - {"onama", "bozma"}) | {"kismen_bozma"}
    if "kismen_bozma" in flags:
        flags.discard("bozma")
        flags.discard("onama")
    if "duzelterek_onama" in flags:
        flags.discard("onama")
    if "kabul_edilemez" in flags and "ihlal" in flags:
        return "karma"
    if len(flags) != 1:
        return "karma"
    (only,) = flags
    if kurul and re.search(r"direnme|ısrar", p) and only in ("onama", "bozma"):
        return "direnme_uygun" if only == "onama" else "direnme_bozma"
    return only


def _normalize_ws(text: str) -> str:
    return re.sub(r"[ \t\r\f\v]+", " ", text)


def hukum(text: str | None, *, court: str = "", source: str = "") -> dict[str, Any] | None:
    """{pasaj, konum:[başlangıç, bitiş] (tam metinde), sinif, oy?, karsi_oy_var?, not} ya da None (kural tutmadı).

    `court`: yalnız Genel Kurul/Kurul ayrımı (direnme sınıfları) için kullanılır.
    """
    if not text or len(text) < 200:
        return None
    base = max(0, len(text) - TAIL)
    tail = text[base:]
    low = tr_lower(tail)
    cut = _DISSENT.search(low)
    if cut:
        tail, low = tail[: cut.start()], low[: cut.start()]
    ends = list(_END.finditer(low))
    if not ends:
        return None
    last = ends[-1]
    # Bitiş cümlesinin sonu: bir sonraki satır sonu ya da ilk ". " (tarih/numara noktalarına takılmamak için satır sonu tercih edilir).
    nl = low.find("\n", last.end())
    stop = nl if nl != -1 and nl - last.end() < 260 else min(len(low), last.end() + 160)
    # Başlangıç: bitişten önceki son hüküm başlığı; yoksa PASSAGE_MAX içinde bir satır başı.
    head = None
    for m in _HEAD.finditer(tail[: last.start()]):
        head = m
    if head is not None and last.start() - head.start() <= PASSAGE_MAX:
        start = head.start() + (1 if low[head.start()] in "\n " else 0)
    else:
        start = max(0, last.start() - 1500)
        window = tail[start:last.start()]
        # Başlık yoksa gerekçe metnini hükme katmamak için: (1) numaralı hüküm listesi varsa ilk bendinden ("1-", "1.", "1)"),
        # (2) yoksa bitiş cümlesinin başından başla.
        items = list(re.finditer(r"(?:^|\n|[.;:,]\s)\s*1\s*[-.)]\s*\S", window))
        if items:
            start += items[-1].start()
        else:
            bounds = list(re.finditer(r"[.!?:]\s+(?=[A-ZÇĞİÖŞÜ])|\n", window))
            if bounds:
                start += bounds[-1].end()
    pasaj = tail[start:stop].strip()
    if len(pasaj) < 30:
        return None
    p = tr_lower(pasaj).replace("\n", " ")  # uzunluk korunur: büyük harf denetimi orijinalle aynı konumda yapılır
    flags = _flags(p, None if source == "emsal" else pasaj.replace("\n", " "))
    # Gönderme/geri çevirme: yalnız başka hüküm fiili yoksa ve fiil büyük harfle yazılmışsa (esas hüküm vurgusu) sınıf sayılır.
    if not flags and re.search(r"GÖNDERİLMESİNE|GERİ ÇEVRİLMESİNE|GERİ ÇEVRİLMESİ", pasaj):
        flags.add("gonderme")
    kurul = "kurul" in tr_lower(court)
    sinif = _resolve(flags, p, kurul)
    if sinif is None:
        return None
    if sinif == "ret" and source == "danistay":
        sinif = "dava_ret"
    out: dict[str, Any] = {
        "pasaj": _normalize_ws(pasaj),
        "konum": [base + start, base + stop],
        "sinif": sinif,
    }
    if re.search(r"oy\s*birli[ğg]i", p):
        out["oy"] = "oybirligi"
    elif re.search(r"oy\s*çoklu[ğg]u", p):
        out["oy"] = "oycoklugu"
        out["karsi_oy_var"] = True
    return out

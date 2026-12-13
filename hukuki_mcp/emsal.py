"""0.4.34: kararın emsal niteliği (kural tabanlı, yalnız mahkeme/kurul adına dayanır; sıralamayı DEĞİŞTİRMEZ).

Etiket, sonuç satırındaki `court` alanından (ve AYM için kimlik önekinden) çıkarılır. Açıklama metinleri sabittir ve
yanıtta etiket başına BİR kez (`emsal_niteligi_notu`) verilir. Emin değilse alan hiç eklenmez.
Hukuki metinler `docs/emsal-niteligi-taslak.md` içinde kullanıcı onayına sunulmuştur.
"""

from __future__ import annotations

import re

from .query import tr_lower

NOTLAR = {
    "buyuk_genel_kurul": (
        "Büyük Genel Kurul kararı. İçtihadı birleştirme kararıysa bağlayıcıdır (metinde 'içtihadı birleştirme' ibaresini "
        "doğrulayın); diğer Büyük Genel Kurul kararları için kararın niteliğini metinden doğrulayın."
    ),
    "ictihat_birlestirme": (
        "İçtihadı birleştirme kurulu kararı. Kural olarak ilgili yargı kolundaki mahkemeler ve daireler için "
        "bağlayıcıdır; kararın niteliğini ve kapsamını metinden doğrulayın."
    ),
    "genel_kurul": (
        "Yargıtay Hukuk/Ceza Genel Kurulu kararı. Daire kararlarına göre içtihat ağırlığı yüksektir; emsal olarak "
        "bağlayıcı değildir. Direnme üzerine verilen karara o dosyada uyulması zorunludur; kararın niteliğini "
        "metinden doğrulayın."
    ),
    "danistay_ust_kurul": (
        "Danıştay İdari/Vergi Dava Daireleri Kurulu kararı. Daire kararlarına göre içtihat ağırlığı yüksektir; "
        "emsal olarak bağlayıcı değildir. Israr üzerine verilen karara o dosyada uyulması zorunludur; kararın "
        "niteliğini metinden doğrulayın."
    ),
    "baskanlar_kurulu": (
        "Başkanlar Kurulu kararı. Çoğunlukla daireler arası iş bölümü uyuşmazlığına ilişkindir; esasa ilişkin emsal "
        "değeri sınırlıdır."
    ),
    "aym": (
        "Anayasa Mahkemesi kararı. Norm denetimi kararları (özellikle iptal) Anayasa m.153 uyarınca yasama, yürütme, "
        "idare ile gerçek ve tüzel kişileri bağlar. Bireysel başvuruda ihlal kararları 6216 sayılı Kanun m.50 uyarınca "
        "somut olay bakımından bağlayıcıdır (yeniden yargılama); benzer olaylar için içtihat değeri yüksektir. "
        "Kararın türünü metinden doğrulayın."
    ),
    "daire": (
        "Yargıtay/Danıştay dairesi kararı. Emsal olarak bağlayıcı değildir (bozma kararı o dosyada bağlar); yerleşik içtihat için aynı dairenin ve üst kurulun "
        "kararlarıyla birlikte değerlendirin."
    ),
    "bam": (
        "Bölge Adliye/İdare Mahkemesi (istinaf) kararı. Emsal olarak bağlayıcı değildir; Yargıtay/Danıştay içtihadıyla "
        "karşılaştırın."
    ),
    "ilk_derece": (
        "İlk derece mahkemesi kararı. Emsal değeri sınırlıdır; yalnız somut olayda yardımcı kaynaktır, "
        "kesinleşip kesinleşmediği ayrıca denetlenmelidir."
    ),
}

_DAIRE = re.compile(r"^(?:\d+\. (?:hukuk|ceza) dairesi|\d+\. daire)$")


def label(court: str | None, doc_id: str | None = None) -> str | None:
    """Mahkeme adından emsal etiketi; tanınmazsa None."""
    if isinstance(doc_id, str) and doc_id.startswith("aym_"):
        return "aym"
    key = " ".join(tr_lower(str(court or "")).split())
    if not key:
        return None
    key = re.sub(r"^(?:yargıtay|danıştay)\s+", "", key)
    if ("içtihat" in key or "içtihad" in key) and "birleştirme" in key:
        # Yargıtay "İçtihadı Birleştirme Büyük Genel Kurulu" / Danıştay "İçtihatları Birleştirme Kurulu"
        return "ictihat_birlestirme"
    if key in ("büyük genel kurulu", "büyük gen.kur.", "büyük genel kurul"):
        return "buyuk_genel_kurul"
    if key in ("hukuk genel kurulu", "ceza genel kurulu"):
        return "genel_kurul"
    if key in ("idare dava daireleri kurulu", "idari dava daireleri kurulu", "vergi dava daireleri kurulu"):
        return "danistay_ust_kurul"
    if "başkanlar kurulu" in key:
        return "baskanlar_kurulu"
    if "bölge adliye mahkemesi" in key or "bölge idare mahkemesi" in key:
        return "bam"
    if _DAIRE.match(key):
        return "daire"
    if "mahkemesi" in key and not any(x in key for x in ("anayasa", "uyuşmazlık", "yüksek", "yargıtay", "danıştay")):
        return "ilk_derece"
    return None


def annotate(payload):
    """Arama/getir yanıtına `emsal_niteligi` (satır başına etiket) ve `emsal_niteligi_notu` (kullanılan etiketlerin sabit
    metni, bir kez) ekler. Tanınmayan satıra dokunmaz; yanıtın başka alanlarını değiştirmez."""
    if not isinstance(payload, dict):
        return payload
    used: set[str] = set()

    def stamp(row):
        if isinstance(row, dict):
            tag = row.get("emsal_niteligi") or label(row.get("court"), row.get("id"))
            if tag in NOTLAR:
                row["emsal_niteligi"] = tag
                used.add(tag)

    rows = payload.get("results")
    if isinstance(rows, list):
        for row in rows:
            stamp(row)
    stamp(payload)
    if used:
        payload["emsal_niteligi_notu"] = {tag: NOTLAR[tag] for tag in sorted(used)}
    return payload

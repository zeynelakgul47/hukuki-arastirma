"""Kurum belgesi yanıtından yerel kayda (Supplement) taşınacak künye/uyarı alanları.

Yerel yoldan (ictihat_getir kimliğiyle, ictihat_icinde_ara, kurum_karari_ara kaynak=yerel, otomatik moddaki
local_results) dönen kurum belgesi, canlı yanıttaki OCR/özet/eksiklik uyarılarını ve künyeyi kaybetmemelidir.
Burada yalnız küçük, düz (metin olmayan) alanlar izinlidir; belge metni (markdown_content vb.) ASLA kopyalanmaz.
"""

from __future__ import annotations

import re

# Uyarı alanları (hukuki doğruluk: OCR, özet, eksik sayfa)
WARNING_KEYS = (
    "ocr",
    "ocr_warning",
    "pdf_incomplete",
    "incomplete",
    "source_note",
    "warning",
    "note",
    "unreadable_pages",
    "pdf",
)
# Künye alanları (kurumlara göre vendor/MVE adları)
IDENTITY_KEYS = (
    "baslik",
    "title",
    "karar_tarihi",
    "karar_no",
    "karar_sayisi",
    "esas_no",
    "tur",
    "kategori",
    "idare",
    "daire",
    "yayin_tarihi",
    "pdf_karar_tarihi",
    "decision_date",
    "decision_number",
    "decision_type",
    "decision_id",
    "icerik_id",
    "karar_id",
    "title_on_landing_page",
    "ozelge_id",
    "ozelge_no",
    "ozelge_tarih",
    "kanun_title",
    "kanun_no",
    "pdf_sha256",
    "ek",
    "ekler",
    "ilam_no",
    "ilam_dosya_no",
    "karar_tarih",
    "tutanak_tarihi",
    "basvuru_no",
    "karar_turu",
    "sikayet_edilen_idare",
    "konu",
    "basvuru_tarihi",
    "sikayet_konusu",
    "alt_konu",
)
WARNING_KEYS += ("body_unread_pages", "pdf_karar_tarihi_uyarisi")
ALLOWED_KEYS = WARNING_KEYS + IDENTITY_KEYS
# Yalnız belirli kurumlara özgü kaynak notları (değerde source_note yoksa kayda yazılır).
INSTITUTION_NOTES = {
    "btk": (
        "decision_date BTK listesindeki tarihtir (yayın tarihi olabilir, sitede hatalı da girilmiş olabilir); kararı okurken dönen "
        "pdf_karar_tarihi PDF'in kendisindeki karar tarihidir, künyede onu esas alın."
    ),
    "gib": (
        "Kaynak: GİB (gib.gov.tr) özelge arama servisi sonuçları. Arama sonucu özet/künye olabilir; "
        "bulunamaması özelgelerin yokluğunu kanıtlamaz, metni ozelge_id ile okuyup resmî kaynaktan doğrulayın."
    ),
    "rekabet": (
        "Kaynak: Rekabet Kurumu (rekabet.gov.tr) karar arama sonuçları. Bulunamaması kararın yokluğunu "
        "kanıtlamaz; metni karar kimliğiyle okuyup resmî kaynaktan doğrulayın."
    ),
    "sayistay": (
        "Kaynak: Sayıştay (sayistay.gov.tr) karar arama sonuçları. Bulunamaması kararın yokluğunu "
        "kanıtlamaz; metni karar kimliğiyle okuyup resmî kaynaktan doğrulayın."
    ),
    "uyusmazlik": (
        "Kaynak: Uyuşmazlık Mahkemesi (kararlar.uyusmazlik.gov.tr) karar arama sonuçları. Bulunamaması "
        "kararın yokluğunu kanıtlamaz; belgeyi resmî kaynaktan doğrulayın."
    ),
    "kdk": (
        "Kaynak: Kamu Denetçiliği Kurumu Kararlar Bilgi Bankası (kararlar.ombudsman.gov.tr). Arama kararın tam "
        "metninde değil, karar özetinde yapılır; yayımlanan kararlar KDK'nın verdiği kararların yalnız küçük bir "
        "kısmıdır. Bulunamaması kararın olmadığını göstermez; gerekçe için belgeyi okuyun."
    ),
}
TEXT_KEYS = ("markdown_content", "markdown_chunk", "content", "text")
_MAX_STR = 2000

# Bağlayıcılık: kurum/belge türüne göre SABİT açıklama (kural tabanlı; metinden çıkarım yapılmaz).
# Madde numarası yazılmaz: yanlış atıf, eksik açıklamadan kötüdür.
BINDING_NOTE = " Genel bilgidir; somut olayda ilgili mevzuatı ve güncel içtihadı kontrol edin."
BINDING_EFFECT = {
    "gib": (
        "Özelge, idarenin yalnız başvuran mükellefin anlattığı somut olaya ilişkin görüşüdür. Mükellefi, "
        "mahkemeleri ve diğer mükellefleri bağlamaz. Özelgeye uyan mükellefe kural olarak vergi cezası ve "
        "gecikme faizi uygulanmaz, vergi aslı istenebilir; idare görüşünü değiştirebilir. Olay veya mevzuat "
        "değiştiyse eski özelge dayanak olmayabilir."
    ),
    "rekabet": (
        "Rekabet Kurulu kararı idari işlemdir; muhatabı teşebbüsleri bağlar ve idari yargıda iptal davasına "
        "konu olabilir; ön araştırma/soruşturma açılması gibi ara kararlar kural olarak ayrıca dava konusu edilemez. "
        "Mahkemeler için emsal bağlayıcılığı yoktur, ancak aynı ihlale dayanan tazminat davalarında Kurul kararı "
        "uygulamada dikkate alınır. Kesinleşip kesinleşmediği bu metinden anlaşılmaz."
    ),
    "kvkk": (
        "Bu metin Kişisel Verileri Koruma Kurulu kararının yayımlanan ÖZETİDİR, kararın kendisi değildir. "
        "Kurul kararı idari işlemdir; muhatabı bağlar. İdari para cezalarına karşı başvuru yolu cezanın tarihine "
        "göre değişir (2024 değişikliğinden önce sulh ceza hâkimliği, sonrasında idari yargı; güncel mevzuatı "
        "kontrol edin). Mahkemeler için emsal bağlayıcılığı yoktur."
    ),
    "bddk": (
        "BDDK Kurul kararı idari işlemdir; muhatabı kuruluşları (düzenleyici nitelikteki kararlarda kapsamındaki "
        "herkesi) bağlar ve idari yargıda dava konusu olabilir. Mahkemeler için emsal bağlayıcılığı yoktur."
    ),
    "btk": (
        "BTK Kurul kararı idari işlemdir; muhatabı işletmeci ve kuruluşları bağlar ve idari yargıda dava konusu "
        "olabilir. Mahkemeler için emsal bağlayıcılığı yoktur."
    ),
    "sigorta_tahkim": (
        "Hakem heyeti kararı uyuşmazlığın taraflarını bağlar; itiraz ve kanun yolları uyuşmazlık tutarına ve "
        "güncel mevzuata göre değişir. Bu kaynak Hakem Karar Dergisi'ndeki SEÇİLMİŞ kararlardır; diğer "
        "dosyalar için emsal bağlayıcılığı yoktur."
    ),
    "sayistay": (
        "Sayıştay kararının bağlayıcılığı türüne göre değişir: Daire kararı (ilam) Temyiz Kurulu'na temyize "
        "açıktır; Temyiz Kurulu kararlarına karşı kanunda yalnız sınırlı olağanüstü yollar öngörülmüştür; Genel Kurul'un içtihadı birleştirme niteliğindeki "
        "kararları Sayıştay daire ve kurullarını bağlar. Karar türü künyede (decision_type) yazılıdır."
    ),
    "kdk": (
        "Kamu Denetçiliği Kurumu kararı (tavsiye veya ret) yargı kararı değildir ve idareyi doğrudan bağlayan bir "
        "hüküm kurmaz: idare tavsiyeye uymak zorunda değildir, ancak kanunda öngörülen süre içinde uygulayıp "
        "uygulamayacağını gerekçesiyle bildirmek zorundadır. Mahkemeler için emsal "
        "bağlayıcılığı yoktur. Kuruma başvuru, idari yargıda dava açma süresini durdurur; durmanın kapsamını ve "
        "sürenin sonradan nasıl işleyeceğini mevzuattan ayrıca kontrol edin."
    ),
    "uyusmazlik": (
        "Uyuşmazlık Mahkemesi kararları kesindir; ilgili merciler görev/hüküm uyuşmazlığında bu "
        "karara uymak zorundadır. Karar, başka konulara genişletilemez."
    ),
}
SAYISTAY_BINDING_BY_TYPE = {
    "daire": (
        "Sayıştay Daire kararı (ilam) Temyiz Kurulu'na temyize açıktır; temyiz süresi dolmamışsa veya temyiz incelemesi "
        "sürüyorsa kesinleşmemiş olabilir. Mahkemeler için emsal bağlayıcılığı yoktur."
    ),
    "temyiz_kurulu": (
        "Sayıştay Temyiz Kurulu Daire kararını onar, bozar veya değiştirir. Kanunda karar düzeltme ve yargılamanın "
        "iadesi gibi sınırlı olağanüstü yollar öngörülmüştür; kararın kesinleşme durumunu kontrol edin. "
        "Mahkemeler için emsal bağlayıcılığı yoktur."
    ),
    "genel_kurul": (
        "Sayıştay Genel Kurulu kararı; içtihadı birleştirme niteliğindeyse Sayıştay daire ve kurullarını bağlar. "
        "Mahkemeler için emsal bağlayıcılığı yoktur."
    ),
}


def binding_effect(kurum, data=None) -> str | None:
    """Kuruma (Sayıştay'da karar türüne) göre sabit bağlayıcılık açıklaması; bilinmeyen kurumda None."""
    if kurum == "sayistay" and isinstance(data, dict):
        kind = data.get("decision_type")
        if kind not in SAYISTAY_BINDING_BY_TYPE and isinstance(data.get("document_data"), dict):
            kind = data["document_data"].get("decision_type")
        if kind in SAYISTAY_BINDING_BY_TYPE:
            return SAYISTAY_BINDING_BY_TYPE[kind] + BINDING_NOTE
    text = BINDING_EFFECT.get(kurum)
    return text + BINDING_NOTE if text else None


def _small(value) -> bool:
    if isinstance(value, bool) or isinstance(value, (int, float)):
        return True
    if isinstance(value, str):
        return len(value) <= _MAX_STR
    if isinstance(value, (list, dict)):
        import json

        try:
            return len(json.dumps(value, ensure_ascii=False)) <= _MAX_STR
        except (TypeError, ValueError):
            return False
    return False


def institution_metadata(value) -> dict:
    """Kurum yanıtından izinli künye/uyarı alanları; iç içe ``document_data`` alanları üst düzeydekini ezmez."""
    out: dict = {}
    if not isinstance(value, dict):
        return out
    sources = [value]
    nested = value.get("document_data")
    if isinstance(nested, dict):
        sources.append(nested)
    for source in sources:
        for key in ALLOWED_KEYS:
            item = source.get(key)
            if key in out or item is None or item == "" or key in TEXT_KEYS:
                continue
            if _small(item):
                out[key] = item
    return out


def extract_body(value) -> str:
    """Yanıttaki asıl metin (üst düzey ya da iç içe)."""
    if not isinstance(value, dict):
        return ""
    for key in TEXT_KEYS:
        if isinstance(value.get(key), str) and value[key].strip():
            return value[key]
    return next(
        (body for x in value.values() if isinstance(x, dict) and (body := extract_body(x))),
        "",
    )


def is_partial(value, parameters) -> bool:
    """Yerel kopya belgenin tamamı değilse True (çok sayfalı/sayfa istenmiş/OCR sınırı/eksik)."""
    if not isinstance(value, dict):
        return False
    try:
        total = int(value.get("total_pages") or 1)
    except (TypeError, ValueError):
        total = 1
    return bool(
        total > 1
        or "page_number" in (parameters or {})
        or value.get("pdf_incomplete")  # OCR sayfa sınırı aşıldı: yerelde tam sanılmasın
        or value.get("incomplete")
    )


# --- Sonuç (hüküm) pasajı: kural tabanlı, yalnız ölçülmüş kurumlarda --------------------------------------------
# Yanlış pasaj, hiç pasajdan kötüdür: GİB (sabit sonuç başlığı yok) ve Sigorta Tahkim (OCR'lı dergi; örnek ölçülmedi)
# kapalıdır. Kapalı kurumda sonuc=None ve açıklayıcı not döner.
RESULT_INSTITUTIONS = ("sayistay", "uyusmazlik", "btk", "kvkk", "bddk", "rekabet")
RESULT_MAX_CHARS = 1500
_L = "A-Za-zÇĞİIÖŞÜçğıöşü0-9"
# Hüküm cümlesini bitiren kalıplar. "karar verilmesi halinde" gibi koşul cümleleri eşleşmez.
_END_PHRASE = re.compile(r"\bkarar\s+(?:ver[iİ]ld[iİ]|ver[iİ]lm[iİ]ş[tT][iİ]r)(?![A-Za-zÇĞİIÖŞÜçğıöşü])\s*[.!]?", re.IGNORECASE)
# Yalnız BÜYÜK HARFLİ sonuç başlığı (gövdedeki küçük harfli "sonuç" sayılmaz).
_HEADING = re.compile(
    rf"(?<![{_L}])(?:SONUÇ VE HÜKÜM|SONUÇ VE KARAR|SONUÇ|HÜKÜM)(?![{_L}])(?![ 	]+[A-ZÇĞİÖŞÜ]{{2,}}(?![a-zçğıöşü]))(?![ 	]*[.…·]{{2,}})"
)
# Çoğunluk kararından sonra gelen karşı oy/azınlık bölümü (hüküm sayılmaz).
_DISSENT_WORDS = (
    r"(?:azınlık\s+(?:düşüncesi|görüşü|oyu)|karşı\s*oy|muhalefet\s+şerhi|ayrışık\s+oy|farklı\s+gerekçe|ek\s+gerekçe)"
)
# Satır başındaki başlık ("Karşı oy gerekçesi:", "IV. AZINLIK GÖRÜŞÜ"); hüküm cümlesi içindeki "...karşı oy çokluğuyla" sayılmaz.
_DISSENT_LINE = re.compile(
    rf"^[ 	#*]*(?:[IVX]+\.|[A-ZÇĞİÖŞÜ]\.|\d+\.)?[ 	]*{_DISSENT_WORDS}(?![{_L}])", re.IGNORECASE | re.MULTILINE
)
# Tek satıra yayılmış metinlerde (Uyuşmazlık) yalnız BÜYÜK HARFLİ başlık güvenilir.
_DISSENT_CAPS = re.compile(
    rf"(?<![{_L}])(?:AZINLIK\s+DÜŞÜNCESİ|AZINLIK\s+GÖRÜŞÜ|AZINLIK\s+OYU|KARŞI\s*OY|MUHALEFET\s+ŞERHİ|AYRIŞIK\s+OY|FARKLI\s+GEREKÇE)(?![{_L}])"
)


def _dissent_start(text: str) -> int | None:
    """Metindeki ilk karşı oy/azınlık/farklı gerekçe bölümünün başlangıcı (yoksa None)."""
    starts = [m.start() for m in (_DISSENT_LINE.search(text), _DISSENT_CAPS.search(text)) if m]
    return min(starts) if starts else None
_PREMISE_MARK = re.compile(r"(?:sonucunda|hareketle)\s*[;:]", re.IGNORECASE)
RESULT_WARNING = "Kural tabanlı otomatik ayıklamadır; hüküm bölümünü tam metinle doğrulayın."


def result_passage(kurum, value) -> dict:
    """Karar metninin hüküm/sonuç pasajı. Dönüş: ``{"sonuc": {...} | None, "sonuc_notu": str | None}``.

    Yalnız okunan sayfa belgenin SON sayfasıysa çalışır (hüküm sona yakındır); ek istek yapılmaz.
    ``sonuc.metin`` her zaman okunan metnin birebir alt dizgisidir."""
    none = lambda note: {"sonuc": None, "sonuc_notu": note}  # noqa: E731
    if kurum not in RESULT_INSTITUTIONS:
        return none("Bu kurumda sonuç bölümü otomatik ayıklanmaz; metnin hüküm kısmını okuyun.")
    if not isinstance(value, dict) or value.get("error") or value.get("error_message"):
        return {"sonuc": None, "sonuc_notu": None}
    if value.get("pdf_incomplete") or value.get("incomplete"):
        return none("Belge eksik okunduğu için sonuç bölümü ayıklanmadı.")
    body = extract_body(value)
    if not body.strip():
        return {"sonuc": None, "sonuc_notu": None}
    heading_only = kurum == "uyusmazlik"  # tek gerçek örnek ölçüldü (HÜKÜM başlıklı): son-cümle yedeği güvenilmez
    if kurum == "sayistay":
        kind = value.get("decision_type") or (value.get("document_data") or {}).get("decision_type")
        if kind == "temyiz_kurulu":
            # Ölçüm (07.11.2026, 4 karar): hüküm (TASDİKİNE/BOZULMASINA...) başta/ortada büyük harfli bentlerde,
            # sonda yalnız gerekçe var; son "karar verilmiştir" cümlesi gerekçedeki bir atıf oluyor → yanlış pasaj.
            return none(
                "Temyiz Kurulu kararlarında hüküm (tasdik/bozma) metnin başında veya ortasında büyük harfli bentlerdedir; "
                "otomatik ayıklanmaz, metni okuyun."
            )
        heading_only = kind != "daire"  # Genel Kurul ve bilinmeyen tür: yalnız SONUÇ/HÜKÜM başlığı güvenilir
    try:
        total = int(value.get("total_pages") or 1)
        page = int(value.get("current_page") or value.get("page_number") or 1)
    except (TypeError, ValueError):
        total, page = 1, 1
    if page < total:
        return none(
            f"Sonuç bölümü genellikle belgenin son sayfasındadır (okunan sayfa {page}/{total}); "
            f"page_number={total} ile okuyun."
        )
    found = _find_result(body, heading_only)
    if found is None:
        return none(
            "Sonuç bölümü otomatik bulunamadı; metnin hüküm kısmını okuyun."
            + (" Son sayfa karşı oy/ek bölümü olabilir; hüküm önceki sayfada bulunabilir." if total > 1 else "")
        )
    text, method, cut = found
    warning = RESULT_WARNING + (" Metnin bir kısmı OCR ile okunmuştur." if value.get("ocr") else "")
    return {
        "sonuc": {"metin": text, "yontem": method, "kesildi": cut, "uyari": warning},
        "sonuc_notu": None,
    }


def _find_result(body: str, heading_only: bool = False):
    """(pasaj, yöntem, kesildi_mi) ya da None. Pasaj ``body``nin birebir alt dizgisidir."""
    # 1) Büyük harfli SONUÇ/HÜKÜM başlığı: başlıktan, bir sonraki azınlık/karşı oy bölümüne kadar olan pencerede
    #    hüküm cümlesi (karar verildi/verilmiştir) varsa o başlık alınır. Metinde birden çok azınlık bölümü olabilir
    #    (ara kararlar); bu yüzden metin ilk azınlık bölümünde KESİLMEZ, pencere başlığa göre kesilir.
    #    Gerekçede alıntılanan başka bir kararın HÜKÜM bölümü (ör. Uyuşmazlık kararında AYM'nin "V. HÜKÜM"ü) kararın
    #    kendi hükmünden önce gelir: bu yüzden karşı oy bölümünden önceki uygun başlıkların SONUNCUSU alınır.
    #    Karşı oydan önce uygun başlık yoksa eski davranış (ilk uygun başlık) korunur.
    body_dissent = _dissent_start(body)
    candidates = []
    for heading in _HEADING.finditer(body):
        window = body[heading.start() : heading.start() + 3 * RESULT_MAX_CHARS]
        cut = _dissent_start(window)
        if cut is not None:
            window = window[:cut]
        ends = list(_END_PHRASE.finditer(window))
        if ends:
            candidates.append((heading.start(), window[: ends[-1].end()]))
    if candidates:
        before = [c for c in candidates if body_dissent is None or c[0] < body_dissent]
        chosen = before[-1] if before else candidates[0]
        return _clip(chosen[1], "baslik", forward=True)
    # 2) Başlıksız: metindeki son hüküm cümlesi. Metinde azınlık/karşı oy bölümü varsa son cümle o bölümden
    #    olabilir; yanlış pasaj vermemek için bu durumda pasaj verilmez.
    if heading_only or _dissent_start(body) is not None:
        return None
    ends = list(_END_PHRASE.finditer(body))
    if not ends:
        return None
    last = ends[-1]
    gap = body.rfind("\n\n", 0, last.start())
    start = gap + 2 if gap >= 0 else 0
    marked = False
    # Hükmü gerekçeden ayıran ön cümle ("...incelenmesi sonucunda;", "...değerlendirmelerinden hareketle;"):
    # hükme en yakın olan, cümle penceresi içinde aranır.
    for mark in _PREMISE_MARK.finditer(body, max(0, last.start() - RESULT_MAX_CHARS), last.start()):
        start, marked = mark.end(), True
    # Kısa ya da cümle ortasından (küçük harfle) başlayan pasaj: önceki paragraflarla genişlet (BTK: "...hususlarına
    # karar verilmiştir." tek başına anlamsızdır, maddeler önceki paragraflardadır).
    while not marked and start > 0 and last.end() - start < RESULT_MAX_CHARS:
        first = body[start : start + 1]
        gap = body.rfind("\n\n", 0, max(start - 2, 0))
        prev_start = gap + 2 if gap >= 0 else 0
        prev = body[prev_start : max(start - 2, 0)].strip()
        # Hüküm madde işaretli liste ise (KVKK/BDDK) listenin tamamı ve ön cümlesi ("...hareketle;") alınır.
        in_list = bool(prev) and (
            prev[-1] in ";:," or (first in "-–•*" and prev[:1] in "-–•*")
        )
        short_or_mid = last.end() - start < 250 or not (first.isupper() or first.isdigit() or first in "-–•(*#")
        if not in_list and not short_or_mid:
            break
        start = prev_start
    return _clip(body[start : last.end()], "son_cumle", forward=False)


def _clip(passage: str, method: str, forward: bool):
    passage = passage.strip()
    if len(passage) <= RESULT_MAX_CHARS:
        return passage, method, False
    if forward:  # başlıktan sonrası: baştan kes, cümle sınırında bitir
        cut = passage[:RESULT_MAX_CHARS]
        edge = max(cut.rfind(". "), cut.rfind(".\n"))
        return (cut[: edge + 1] if edge > RESULT_MAX_CHARS // 2 else cut).strip(), method, True
    cut = passage[-RESULT_MAX_CHARS:]  # sondan geriye: hüküm cümlesi korunur, baştan kırp
    space = cut.find(" ")
    return (cut[space + 1 :] if 0 <= space < 80 else cut).strip(), method, True


OCR_WARNING = (
    "Bu metnin bir kısmı PDF görüntüsünden OCR ile okundu; rakam, tarih, sayı ve "
    "Türkçe karakterlerde okuma hatası olabilir. Alıntı veya kesin değerlendirme "
    "öncesi Resmî Gazete/mevzuat.gov.tr PDF'i ile karşılaştırın."
)


BODY_UNREAD_WARNING = (
    "{count} sayfada gövde metni okunamadı (sayfa gövdesi görüntü; metin katmanında yalnız üst bilgi/başlık var; "
    "sayfa: {pages}). OCR kurulu değil, başarısız oldu, sayfa sınırı aşıldı ya da OCR hatasız ama boş çıktı verdi: bu metin belgenin tamamı değildir. "
    "Resmî Gazete/mevzuat.gov.tr PDF'ine bakın."
)


def _pdf_fields(doc) -> dict:
    if not getattr(doc, "text_source", None):
        return {}
    fields = {"pdf": {"pages": doc.pdf_pages, "pages_read": doc.pages_read, "ocr_pages": doc.ocr_pages}}
    if doc.text_source == "ocr":
        fields["ocr"] = True
        fields["ocr_warning"] = OCR_WARNING
    if doc.pdf_pages and doc.pages_read is not None and doc.pages_read < doc.pdf_pages:
        fields["pdf_incomplete"] = True
    unread = list(getattr(doc, "body_unread_pages", None) or [])
    if unread:
        # Metin katmanında yalnız üst bilgi/başlık var, gövde görüntüde: OCR yok/başarısız -> sessiz kalınmaz.
        fields["pdf_incomplete"] = True
        fields["body_unread_pages"] = unread
        fields["warning"] = BODY_UNREAD_WARNING.format(
            count=len(unread), pages=", ".join(str(n) for n in unread[:20]) + (" ..." if len(unread) > 20 else "")
        )
    return fields

"""A small shared query dialect: implicit AND, quoted phrases, AND/OR/NOT."""

import re
import unicodedata
from functools import lru_cache
from itertools import islice


def tr_lower(value: str) -> str:
    return value.replace("İ", "i").replace("I", "ı").lower()


def term_support(text: str, terms) -> int:
    """Metinde kaç anahtar terimin geçtiğini sayar (anlamsal sonucun kelime desteği).
    Terim çok sözcüklüyse her sözcüğün ilk 5 karakterlik gövdesi (ı→i katlanmış, küçük harf) metinde alt dizgi olarak aranır;
    böylece "kira" → "kiraya/kiracı", "tahliye" → "tahliyesine" gibi ek almış biçimler de sayılır."""
    folded = tr_lower(text).replace("ı", "i")
    count = 0
    for term in terms:
        stems = [tr_lower(w).replace("ı", "i")[:5] for w in str(term).split()]
        if stems and all(stem in folded for stem in stems):
            count += 1
    return count


_FAILED_BODY_PREFIXES = ("ERROR", "HATA", "UNSUPPORTED CONTENT TYPE")


def failed_document_body(body) -> bool:
    """True for empty bodies and vendor conversion messages that are not decision text."""
    return not isinstance(body, str) or not body.strip() or (
        body.lstrip()[:40].upper().startswith(_FAILED_BODY_PREFIXES)
    )


def court_key(value: str) -> str:
    """Fold a court name so "2.Fikri" and "2. Fikri" compare equal."""
    return " ".join(re.sub(r"\s*\.\s*", ". ", tr_lower(value or "")).split())


_HIGH_COURT_PREFIX = re.compile(r"^(?:yargıtay|danıştay)\s+")


@lru_cache(maxsize=256)
def _court_pattern(wanted: str):
    key = _HIGH_COURT_PREFIX.sub("", court_key(wanted))
    if not key:
        return None
    # A filter that starts with a chamber number ("3. Hukuk Dairesi") names a
    # Yargıtay/Danıştay chamber, so it must start the court name; regional
    # chambers need their city ("İstanbul Bölge Adliye Mahkemesi 3. Hukuk").
    head = "^" if key[0].isdigit() else r"(?<!\w)"
    # A trailing number must not continue ("1." != "11.").
    tail = r"(?![0-9])" if key[-1].isdigit() else ""
    return re.compile(head + re.escape(key) + tail)


def court_matches(court: str | None, wanted: str) -> bool:
    """Word-bounded court filter: "1. Hukuk Dairesi" never matches "11. Hukuk Dairesi"."""
    pattern = _court_pattern(wanted or "")
    if pattern is None:
        return True
    return pattern.search(_HIGH_COURT_PREFIX.sub("", court_key(court or ""))) is not None


def court_identity(value: str | None) -> str:
    """Comparable court name: "Yargıtay 9. Hukuk Dairesi" == "9. Hukuk Dairesi"."""
    return _HIGH_COURT_PREFIX.sub("", court_key(value or ""))


def court_prefilter(wanted: str) -> str:
    """Longest letter-only word of the filter, for a fast SQL instr() pre-check."""
    words = re.findall(r"[^\W\d_]+", court_key(wanted))
    return max(words, key=len) if words else ""


def compile_query(query: str, *, local: bool = True, changed: list | None = None) -> str:
    """`changed` (yalnız canlı yol): sorgu Bedesten için değiştirildiyse içine True eklenir."""
    if not local:
        query = unicodedata.normalize("NFC", query)  # ayrık İ (I+U+0307) harf olarak kalsın
    if not query.strip():
        return ""
    if len(query) > 2000 or any(c in query for c in "*?~"):
        raise ValueError(
            "Sorgu en çok 2000 karakter olabilir; *, ? ve ~ desteklenmiyor."
        )
    tokens = re.findall(r'[+-]?"[^"\n]*"|[()]|[^\s()"]+', query)
    if query.count('"') % 2 or len(tokens) > 80:
        raise ValueError("Sorgudaki tırnakları ve terim sayısını kontrol edin.")
    if not local:
        # Yalnız noktalamadan oluşan terimler ("–", "/", "...") Bedesten için anlamsızdır: düşür.
        kept = [t for t in tokens if t in "()" or re.search(r"[^\W_]", t)]
        if len(kept) != len(tokens) and changed is not None:
            changed.append(True)
        tokens = kept
        if not tokens or all(t in "()" for t in tokens):
            raise ValueError("Canlı arama için harf veya rakam içeren bir terim gerekli.")
    pos = 0

    def atom():
        nonlocal pos
        if pos >= len(tokens):
            raise ValueError("Arama operatöründen sonra bir terim gerekli.")
        token = tokens[pos]
        pos += 1
        if token == "(":
            value = expr()
            if pos >= len(tokens) or tokens[pos] != ")":
                raise ValueError("Kapanmayan parantez.")
            pos += 1
            return "(" + value + ")"
        if token in ("AND", "OR", "NOT", ")") or token.startswith("-"):
            raise ValueError("Önce aranacak olumlu bir terim yazın.")
        token = token.removeprefix("+").strip('"')
        if not local:
            # Bedesten yalnız harf/rakam kabul eder; kesme, nokta, eğik çizgi isteği reddettirir.
            clean = " ".join(re.sub(r"[\W_]+", " ", token).split())
            if clean != token and changed is not None:
                changed.append(True)
            token = clean
        if not token.strip():
            raise ValueError("Boş arama terimi.")
        return '"' + (tr_lower(token) if local else token).replace('"', '""') + '"'

    def conjunction():
        nonlocal pos
        value = atom()
        while pos < len(tokens) and tokens[pos] not in (")", "OR"):
            op = "AND"
            if tokens[pos] in ("AND", "NOT"):
                op = tokens[pos]
                pos += 1
            elif tokens[pos].startswith("-"):
                op = "NOT"
                tokens[pos] = tokens[pos][1:]
            value = "(" + value + " " + op + " " + atom() + ")"
        return value

    def expr():
        nonlocal pos
        value = conjunction()
        while pos < len(tokens) and tokens[pos] == "OR":
            pos += 1
            value = "(" + value + " OR " + conjunction() + ")"
        return value

    result = expr()
    if pos != len(tokens):
        raise ValueError("Fazla kapanış parantezi.")
    return result


def _tolerant_stem(word: str) -> str:
    """Ek toleransı için kök: ≤4 harf, rakam/noktalama içeren (künye, madde no) sözcükler birebir kalır;
    5 harfli → ilk 4, daha uzun → ilk 5 harf (ölçüm: 5 harfli kök arşivde <1 sn, 4 harfli daha yavaş ve gürültülü)."""
    if len(word) <= 4 or not word.isalpha():
        return word
    return word[: 4 if len(word) == 5 else 5]


def tolerant_fts(kelimeler) -> tuple[str, dict[str, str], str] | None:
    """Ek farkına toleranslı FTS5 ifadesi: her kelime öğesi (çok sözcüklüyse sözcük başına kök-önek, `+` ile sıralı öbek) VE ile bağlanır.
    Döner: (fts, {öğe: kök gösterimi}, özet-pasaj sorgusu) ya da hiçbir sözcük kısalmıyorsa None (tolerans anlamsız).
    Kullanıcı `*` yazamaz (`compile_query` reddeder); önekler yalnız burada üretilir. ı/i katlanmaz: indeks da katlamıyor."""
    parts, shown, snippet = [], {}, []
    changed = False
    for item in kelimeler:
        words = tr_lower(str(item)).split()
        if not words or any('"' in w for w in words):
            return None
        stems = [_tolerant_stem(w) for w in words]
        changed = changed or stems != words
        pieces = ['"' + (s if s != w else w) + '"' + ("*" if s != w else "") for w, s in zip(words, stems)]
        parts.append(" + ".join(pieces))  # FTS5 öbek birleştirme: sıra ve bitişiklik korunur ("icra"* + "mahke"*)
        shown[str(item)] = " ".join(s + ("*" if s != w else "") for w, s in zip(words, stems))
        snippet.extend('"' + stem + '"' for stem in stems)  # tırnaklı: compile_query "madde 4)" gibi kökte hata vermesin
    if not changed:
        return None
    return " AND ".join(parts), shown, " ".join(snippet)


def tolerant_phrase_pattern(keyword: str):
    """Mevzuat içi düz ifade aramasında ek farkına toleranslı (sıralı, bitişik sözcük) desen; hiçbir sözcük kısalmıyorsa None.
    "izninin iptali" → `izni\\w*\\s+iptal\\w*`. Yalnız birebir eşleşme YOKKEN denenir; sonuç `yaklasik_eslesme` olarak işaretlenir."""
    words = tr_lower(keyword).split()
    if not words or len(words) > 8 or any(not w.isalpha() for w in words):
        return None
    stems = [_tolerant_stem(w) for w in words]
    if stems == words:
        return None
    parts = [re.escape(s) + (r"\w*" if s != w else r"(?!\w)") for w, s in zip(words, stems)]
    return re.compile(r"(?<!\w)" + r"\s+".join(parts))


def passages(text: str, query: str, width: int = 1200, limit: int = 5) -> list[dict]:
    """Rank literal positive-term contexts; do not invent a semantic holding."""
    compile_query(query)
    tokens = re.findall(r'-?"[^"]+"|[\wçğıöşüÇĞİÖŞÜ-]+', query)
    terms, exclude = [], False
    for token in tokens:
        if token == "NOT":
            exclude = True
            continue
        if token in ("AND", "OR"):
            continue
        if not exclude and not token.startswith("-"):
            term = tr_lower(token.strip('"+'))
            if term and term not in terms:
                terms.append(term)
        exclude = False
    # Keep indices in the original string, including unusual Unicode letters
    # whose lowercase representation expands into several codepoints.
    folded_parts = [tr_lower(c) for c in text]
    folded = "".join(folded_parts)
    offsets = [i for i, part in enumerate(folded_parts) for _ in part]
    candidates = set()
    for term in terms:
        for match in islice(re.finditer(re.escape(term), folded), 200):
            candidates.add(max(0, offsets[match.start()] - width // 3))
    ranked = []
    for start in candidates:
        end = min(len(text), start + width)
        # Include paragraph edges when nearby without unbounded output.
        boundary = text.rfind("\n", max(0, start - 150), start)
        if boundary >= 0:
            start = boundary + 1
        boundary = text.find("\n", end, min(len(text), end + 150))
        if boundary >= 0:
            end = boundary
        body = text[start:end]
        matched = [t for t in terms if t in tr_lower(body)]
        ranked.append(
            {"text": body, "start": start, "end": end, "matched_terms": matched}
        )
    ranked.sort(key=lambda r: (-len(r["matched_terms"]), r["start"]))
    selected = []
    for row in ranked:
        if any(
            max(row["start"], old["start"]) < min(row["end"], old["end"])
            for old in selected
        ):
            continue
        selected.append(row)
        if len(selected) >= limit:
            break
    return selected


_PUNCTUATION_FOLD = str.maketrans({
    "“": '"', "”": '"', "„": '"', "«": '"', "»": '"', "″": '"',
    "‘": "'", "’": "'", "‚": "'", "`": "'", "´": "'", "′": "'",
    "–": "-", "—": "-", "‐": "-", "‑": "-", "−": "-", "…": "...",
})


def _fold_punctuation(value: str) -> str:
    return tr_lower(value).translate(_PUNCTUATION_FOLD)


def verify_quote(text: str, quote: str, context: int = 300) -> dict:
    """Alıntının metinde geçip geçmediği: birebir > yalnız boşluk farkı > yalnız boşluk ve büyük/küçük harf farkı.
    Hukuki değerlendirme yapmaz (cümlenin mahkeme görüşü mü taraf iddiası mı olduğu bağlamdan okunur)."""
    quote = quote.strip()
    if not 8 <= len(quote) <= 4000:
        raise ValueError("Alıntı 8–4000 karakter olmalı.")
    found = None
    start = text.find(quote)
    if start >= 0:
        found = ("birebir", start, start + len(quote))
    else:
        pattern = r"\s+".join(re.escape(word) for word in quote.split())
        match = re.search(pattern, text)
        if match:
            found = ("bosluk_farki", match.start(), match.end())
        else:
            # Önce Türkçe büyük/küçük harf (İ/ı), sonra tırnak/kesme/tire türü katlanır; karakter konumları korunur.
            for status, fold in (("buyuk_kucuk_harf_farki", tr_lower), ("noktalama_farki", _fold_punctuation)):
                folded_parts = [fold(c) for c in text]
                folded = "".join(folded_parts)
                offsets = [i for i, part in enumerate(folded_parts) for _ in part]
                pattern = r"\s+".join(re.escape("".join(fold(c) for c in word)) for word in quote.split())
                match = re.search(pattern, folded)
                if match:
                    found = (status, offsets[match.start()], offsets[match.end() - 1] + 1)
                    break
    if not found:
        return {
            "durum": "bulunamadi",
            "not": "Alıntı taranan metinde birebir, boşluk, büyük/küçük harf veya tırnak/kesme/tire türü farkıyla bulunamadı. "
            "Satır sonunda tireyle bölünmüş kelime, kelime değişikliği, kısaltma veya başka karardan alıntı olabilir; "
            "metni ictihat_getir ile okuyun. Bulunamaması tek başına alıntının uydurulduğunu kanıtlamaz.",
        }
    status, begin, end = found
    return {
        "durum": status,
        "start": begin,
        "end": end,
        "alinti": text[begin:end],
        "baglam": text[max(0, begin - context) : min(len(text), end + context)],
        "baglam_start": max(0, begin - context),
        "not": "Eşleşme yalnız metnin kararda geçtiğini gösterir; cümlenin mahkeme görüşü mü, taraf iddiası mı, "
        "alıntılanan başka karar mı olduğunu baglam alanından okuyun.",
    }


def sentence_snippet_query(sentence: str, max_words: int = 40) -> str:
    """Serbest soru cümlesinden parça (snippet) konumlandırmak için güvenli kelime sorgusu.

    Anlamsal/karma aramada soru cümlesi doğal dildir ("...mümkün mü?", tırnak, parantez, "*", "~", "AND" olabilir);
    `compile_query` bunları reddeder. Burada yalnız sözcükler (≥3 harf ya da sayı) alınır; operatör sözcükleri düşer.
    """
    words: list[str] = []
    used = 0
    for word in re.findall(r"[\wçğıöşüÇĞİÖŞÜ]+", sentence):
        if word in ("AND", "OR", "NOT") or word.startswith("_"):
            continue
        if (len(word) >= 3 or word.isdigit()) and word not in words:
            if used + len(word) + 1 > 1500:  # compile_query 2000 karakter sınırı: uç girdide de hata çıkmasın
                break
            words.append(word)
            used += len(word) + 1
        if len(words) >= max_words:
            break
    return " ".join(words)


def excerpt(text: str, query: str, width: int = 650) -> dict:
    hits = passages(text, query, width, 1) if query.strip() else []
    return (
        hits[0]
        if hits
        else {"text": text[:width], "start": 0, "end": min(width, len(text))}
    )


def turkey_day(
    raw: str | None,
    shown: str | None = "",
    *,
    naive_as_is: bool = False,
    unparsable: str = "prefix",
) -> str | None:
    """Karar gününü Türkiye takvimine göre ``YYYY-MM-DD`` verir (tek ortak yardımcı).

    Bedesten ``kararTarihi`` UTC anıdır (21:00Z/22:00Z = ertesi gün); önce ``kararTarihiStr`` (GG.AA.YYYY) kullanılır,
    yoksa UTC an Europe/Istanbul gününe çevrilir. Çağıran başına farklı (korunmuş) davranışlar:

    - ``naive_as_is``: saat dilimi bilgisi olmayan damga False iken UTC sayılıp Türkiye gününe çevrilir (canlı arama,
      künye); True iken damganın kendi takvim günü olduğu gibi alınır (arşiv senkronu).
    - ``unparsable``: çözülemeyen değerde ``"prefix"`` ilk 10 karakteri döner (canlı arama), ``"strict"`` ilk 10
      karakteri ``date.fromisoformat`` ile doğrular ve geçersizse ValueError fırlatır (senkron: bozuk gün sessizce
      kuyruğa girmesin), ``"none"`` ``None`` döner (künye düzeltmesi).
    """
    from datetime import UTC, date, datetime
    from zoneinfo import ZoneInfo

    if "." in (shown or ""):
        try:
            return datetime.strptime(shown, "%d.%m.%Y").date().isoformat()  # noqa: DTZ007 - yalnız takvim günü
        except ValueError:
            pass
    text = str(raw or "")
    try:
        instant = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        if unparsable == "none":
            return None
        if unparsable == "strict":
            return date.fromisoformat(text[:10]).isoformat()
        return text[:10]
    if instant.tzinfo is None:
        if naive_as_is:
            return instant.date().isoformat()
        instant = instant.replace(tzinfo=UTC)
    return instant.astimezone(ZoneInfo("Europe/Istanbul")).date().isoformat()

"""Ham pydantic / İngilizce istisna metinlerini anlaşılır Türkçe mesaja çevirir.

Yalnız hata mesajı değişir: hata türü (isError), alan adı ve girilen değer korunur; başarılı yanıtlara
dokunulmaz. ``compact.CompactResponses`` hata anında ``explain`` çağırır; ``None`` dönerse özgün hata aynen kalır.
"""

from __future__ import annotations

import re
from typing import Any

# Çağrı kimliğini içeren alanlar: model doğrulama hatasında "hangi belge" bilgisi kaybolmasın.
_ID_KEYS = ("documentId", "mevzuat_id", "madde_id", "id", "kurum", "parametreler")
_MAX_SHOWN = 80


def _shown(value: Any) -> str:
    text = repr(value)
    return text if len(text) <= _MAX_SHOWN else text[: _MAX_SHOWN - 1] + "…"


def _type_name(value: Any) -> str:
    return {
        "int": "tam sayı", "str": "metin", "float": "ondalık sayı", "bool": "doğru/yanlış",
        "list": "liste", "dict": "nesne", "NoneType": "boş",
    }.get(type(value).__name__, type(value).__name__)


def _field(loc: tuple) -> str:
    out = ""
    for part in loc:
        out += f"[{part}]" if isinstance(part, int) else (("." if out else "") + str(part))
    return out or "(girdi)"


def _describe(error: dict, valid_params: list[str] | None) -> str:
    """Tek pydantic hatası -> 'alan: açıklama (girilen: değer)'."""
    kind, ctx = error.get("type", ""), error.get("ctx") or {}
    name, given = _field(tuple(error.get("loc", ()))), error.get("input")
    shown = f" (girilen: {_shown(given)})"
    if kind in ("less_than_equal", "less_than"):
        limit = ctx.get("le", ctx.get("lt"))
        return f"{name}: en çok {limit} olabilir{shown}"
    if kind in ("greater_than_equal", "greater_than"):
        limit = ctx.get("ge", ctx.get("gt"))
        return f"{name}: en az {limit} olmalı{shown}"
    if kind in ("int_parsing", "int_type", "int_from_float"):
        return f"{name}: tam sayı olmalı{shown}"
    if kind == "string_type":
        hint = "; sayıyı tırnak içinde metin olarak verin" if isinstance(given, (int, float)) else ""
        return f"{name}: metin olmalı, {_type_name(given)} verildi{shown}{hint}"
    if kind in ("bool_parsing", "bool_type"):
        return f"{name}: true/false olmalı{shown}"
    if kind == "literal_error":
        expected = str(ctx.get("expected", "?")).replace(" or ", " veya ")
        return f"{name}: geçerli değerlerden biri olmalı: {expected}{shown}"
    if kind in ("missing_argument", "missing"):
        return f"{name}: zorunlu parametre eksik"
    if kind == "unexpected_keyword_argument":
        return f"{name}: bilinmeyen parametre{shown}"
    if kind in ("list_type", "tuple_type", "set_type"):
        return f"{name}: liste olmalı{shown}"
    if kind in ("dict_type", "model_type", "model_attributes_type"):
        return f"{name}: nesne olmalı{shown}"
    if kind in ("too_long", "too_short"):
        limit = ctx.get("max_length", ctx.get("min_length"))
        word = "en çok" if kind == "too_long" else "en az"
        return f"{name}: {word} {limit} öğe olmalı"
    if kind in ("string_too_long", "string_too_short"):
        limit = ctx.get("max_length", ctx.get("min_length"))
        word = "en çok" if kind == "string_too_long" else "en az"
        return f"{name}: {word} {limit} karakter olmalı"
    # Bilinmeyen tür: özgün (İngilizce) ayrıntı kaybolmasın.
    return f"{name}: geçersiz değer — {error.get('msg', kind)}{shown}"


def _flatten(value: Any, keys: set, values: set, depth: int = 0) -> None:
    """Çağrı argümanlarındaki (iç içe dict/liste dahil) anahtar adlarını ve skaler değerleri toplar."""
    if depth > 6:
        return
    if isinstance(value, dict):
        for key, item in value.items():
            keys.add(str(key))
            _flatten(item, keys, values, depth + 1)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _flatten(item, keys, values, depth + 1)
    elif value is not None and not isinstance(value, bool):
        text = str(value).strip()
        if text:
            values.add(text)


def _argument_tokens(arguments: Any) -> tuple[set, set]:
    keys: set = set()
    values: set = set()
    _flatten(arguments, keys, values)
    return keys, values


def _comes_from_arguments(items: list, arguments: Any) -> bool:
    """Hata ``loc`` alanı bir argüman adıyla ya da hatalı girdi değeri bir argüman değeriyle eşleşiyorsa True."""
    keys, values = _argument_tokens(arguments)
    for error in items:
        if any(str(part) in keys for part in error.get("loc", ()) if isinstance(part, str)):
            return True
        given = error.get("input")
        if isinstance(given, (str, int, float)) and not isinstance(given, bool) and str(given).strip() in values:
            return True
    return False


def _call_context(arguments: dict | None) -> str:
    if not isinstance(arguments, dict):
        return ""
    shown = {k: arguments[k] for k in _ID_KEYS if k in arguments}
    return f" Girilen: {', '.join(f'{k}={_shown(v)}' for k, v in shown.items())}." if shown else ""


def explain(exc: BaseException, tool: str, arguments: dict | None, valid_params: list[str] | None = None) -> str | None:
    """Türkçe mesaj; tanınmayan hata için ``None`` (özgün hata dokunulmadan iletilir)."""
    errors = getattr(exc, "errors", None)
    if type(exc).__name__ == "ValidationError" and callable(errors):
        try:
            items = list(errors(include_url=False))
        except Exception:  # noqa: BLE001
            return None
        title = str(getattr(exc, "title", "") or "")
        if title.startswith("call["):
            known = ""
            if valid_params and any(e.get("type") == "unexpected_keyword_argument" for e in items):
                known = f" Bu aracın parametreleri: {', '.join(valid_params)}."
            return f"Geçersiz parametre ({tool}): " + "; ".join(_describe(e, valid_params) for e in items) + "." + known
        if not title.endswith("Response"):
            described = "; ".join(_describe(e, valid_params) for e in items) + "."
            if _comes_from_arguments(items, arguments):
                # Hata alanı/değeri çağrı argümanlarından geliyor (örn. yanlış `parametreler`): girdi hatası.
                return f"Geçersiz girdi ({tool}): " + described + _call_context(arguments)
            # Kaynağı belirsiz: ne kullanıcıya ne kaynağa yüklenir.
            return (
                f"Doğrulama hatası ({tool}; model: {title or '?'}): " + described
                + " Girdiniz ya da kaynağın yanıtı beklenen biçimde olmayabilir; parametreleri kontrol edip kimliği arama sonucundan alın."
                + _call_context(arguments)
            )
        # Kaynak yanıtının modeli okunamadı (örn. BedestenDocumentResponse.data boş): kimlik geçersiz/yok.
        fields = ", ".join(sorted({_field(tuple(e.get("loc", ()))) for e in items})) or "?"
        return (
            f"Kaynak yanıtı beklenen biçimde okunamadı ({title or 'model'}; alan: {fields}). "
            "Kaynak boş yanıt verdi: belge kimliği geçersiz veya kaynakta yok olabilir; kimliği arama sonucundan alın."
            + _call_context(arguments)
        )
    text = str(exc)
    match = re.search(r"Invalid isoformat string: (.+)$", text)
    if match:
        raw = match.group(1).strip()
        given = raw[1:-1] if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in "'\"" else raw
        if given.strip() in _argument_tokens(arguments)[1]:  # iç içe filtreler/parametreler dahil
            return f"Tarih YYYY-MM-DD biçiminde olmalı (örn. 2023-12-31); girilen: {raw}."
        # Girdi alanıyla eşleşmiyor: bozuk tarih kaynaktan gelmiş; kullanıcıya "girdiğiniz" denmez.
        return f"Kaynak yanıtındaki bir tarih okunamadı (değer: {raw}); sonucu kaynakta doğrulayın."
    if "badly formed hexadecimal UUID string" in text:
        return "AYM belge kimliği UUID biçiminde olmalı (arama sonucundaki id değerini kullanın)." + _call_context(arguments)
    return None

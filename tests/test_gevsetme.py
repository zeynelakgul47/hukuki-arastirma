"""ictihat_ara sıfır sonuç gevşetmesi (0.4.33)."""

import pytest

from hukuki_mcp.gevsetme import items_to_query, query_items


@pytest.mark.parametrize(
    "query, expected",
    [
        ('"muris muvazaası" "tapu iptal" mal', ["muris muvazaası", "tapu iptal", "mal"]),
        ("kira tahliye", ["kira", "tahliye"]),
        ('"ciro yetkisi" "borca itiraz" 169/a "para cezası"', ["ciro yetkisi", "borca itiraz", "169/a", "para cezası"]),
        ("kira AND tahliye", ["kira", "tahliye"]),  # açık AND = örtük AND
        ('+"kira bedeli" Kira', ["kira bedeli", "Kira"]),  # + öneki atılır; büyük/küçük harf tekrarı birleşir
        ('"kira" "kira"', ["kira"]),
        ("kira / tahliye", ["kira", "tahliye"]),  # yalnız noktalama tokenı atılır
        ('"  çok   boşluk  " x', ["çok boşluk", "x"]),
    ],
)
def test_query_items_pure_and(query, expected):
    assert query_items(query) == expected


@pytest.mark.parametrize("query", ["kira OR tahliye", "kira NOT tahliye", "(kira tahliye)", "kira -tahliye", "kira - tahliye", "", "   ", '" "', "- /"])
def test_query_items_rejects_ambiguous_or_empty(query):
    assert query_items(query) is None


def test_items_to_query_round_trip():
    items = ["ciro yetkisi", "borca itiraz", "169/a"]
    assert items_to_query(items) == '"ciro yetkisi" "borca itiraz" 169/a'
    assert query_items(items_to_query(items)) == items


# ---------- run(): yerel → canlı sıra, bütçe, tetik ----------
import asyncio  # noqa: E402

from hukuki_mcp import gevsetme  # noqa: E402
from hukuki_mcp.research import Research  # noqa: E402

ITEMS = ["muris muvazaası", "bedel ödenmemesi", "mal kaçırma amacı"]


class Fakes:
    def __init__(self, local_rows=None, live_by_query=None, counts=None, left=100.0, live_error=None):
        self.local_rows, self.live_by_query, self.counts_value = local_rows or [], live_by_query or {}, counts
        self.left, self.live_error = left, live_error
        self.local_calls, self.live_calls = [], []

    async def local(self, items):
        self.local_calls.append(list(items))
        if self.local_rows == "boom":
            raise RuntimeError("x")
        return {"results": self.local_rows, **({"dropped_terms": ["bedel ödenmemesi"], "relaxed": True,
                                                  "warnings": ["w-yerel"]} if self.local_rows else {})}

    async def live(self, query):
        self.live_calls.append(query)
        if self.live_error:
            return {"results": [], "error": self.live_error}
        return {"results": self.live_by_query.get(query, [])}

    async def counts(self, items):
        return self.counts_value

    def run(self, items=ITEMS, kaynak="otomatik"):
        return asyncio.run(gevsetme.run(items, kaynak=kaynak, local=self.local, live=self.live, counts=self.counts,
                                        time_left=lambda: self.left))


def test_local_stage_first_and_no_live_request_when_it_finds():
    f = Fakes(local_rows=[{"id": "yargitay:1"}])
    out = f.run()
    assert f.live_calls == [] and out["relaxation"]["asama"] == "yerel"
    assert out["results"][0]["kelime_azaltma"] is True and out["relaxation"]["dropped_terms"] == ["bedel ödenmemesi"]
    assert any("doğrulayın" in w for w in out["warnings"]) and "partial" not in out


def test_live_unquoted_first_then_most_common_dropped_and_at_most_two_requests():
    counts = {"muris muvazaası": 17000, "bedel ödenmemesi": 500, "mal kaçırma amacı": 3600}
    f = Fakes(counts=counts)
    out = f.run()
    assert f.live_calls == ["muris muvazaası bedel ödenmemesi mal kaçırma amacı", "bedel ödenmemesi mal kaçırma amacı"]
    assert out["attempts"][-1]["cikarilan"] == ["muris muvazaası"] and "results" not in out  # sonuçsuz: yalnız denemeler
    f = Fakes(counts=counts, live_by_query={"muris muvazaası bedel ödenmemesi mal kaçırma amacı": [{"id": "yargitay:9"}]})
    out = f.run()
    assert len(f.live_calls) == 1 and out["relaxation"]["asama"] == "canli" and out["results"][0]["gevsetme"] == "tirnaksiz"
    assert "tırnakları kaldırıldı" in out["warnings"][0]


def test_absent_item_is_dropped_first_when_not_all_absent():
    f = Fakes(counts={"muris muvazaası": 10, "bedel ödenmemesi": 0, "mal kaçırma amacı": 5})
    f.run()
    assert f.live_calls[1] == "muris muvazaası mal kaçırma amacı"


def test_kaynak_selects_stages():
    f = Fakes(local_rows=[{"id": "yargitay:1"}])
    f.run(kaynak="yerel")
    assert f.live_calls == []
    f = Fakes(counts={})
    f.run(kaynak="canli")
    assert f.local_calls == [] and f.live_calls  # canlı-yalnız: yerel arşiv aranmaz


def test_budget_error_and_single_words():
    f = Fakes(left=5.0, counts={})
    out = f.run()
    assert f.live_calls == [] and out["partial"] and "süre bütçesi" in out["partial_warnings"][-1]
    f = Fakes(live_error="TimeoutError", counts={})
    out = f.run()
    assert len(f.live_calls) == 1 and out["partial"] and "daha fazla deneme yapılmadı" in out["partial_warnings"][-1]
    # çıplak kelimeler, 2 öğe: tırnak kaldırılacak/çıkarılacak bir şey yok → canlı istek yok, deneme yok
    f = Fakes(counts={"a": 1, "b": 2})
    assert f.run(items=["kira", "tahliye"], kaynak="canli") is None and f.live_calls == []
    assert Fakes(local_rows="boom").run(kaynak="yerel")["partial"]  # yerel hata sessiz kalmaz


# ---------- Research kancası ----------
class Idx:
    def search(self, query, **args):
        return {"results": [], "coverage": {"complete": True}, "has_more": False}


def _research(relax_result, calls):
    async def live(q, **kw):
        return {"results": []}

    async def relax(items, **kw):
        calls.append(items)
        return relax_result

    return Research(Idx(), live, relax=relax)


GOT = {"results": [{"id": "yargitay:5"}], "attempts": [{"query": "x", "asama": "yerel", "results": 1}],
       "relaxation": {"asama": "yerel", "query": "x", "dropped_terms": []}, "warnings": ["uyarı"]}


@pytest.mark.asyncio
async def test_research_applies_relaxation_only_on_zero_first_page():
    calls = []
    out = await _research(GOT, calls).search('"kira bedeli" tahliye')
    assert calls == [["kira bedeli", "tahliye"]] and out["relaxed"] is True
    assert out["original_query"] == '"kira bedeli" tahliye' and out["query_used"] == "x" and out["warnings"] == ["uyarı"]
    assert out["results"][0]["id"] == "yargitay:5" and "Sonuç bulunamadı" not in out["note"]
    assert [a["query"] for a in out["query_attempts"]] == ['"kira bedeli" tahliye', "x"]
    for kwargs in ({"page": 2}, {"esas_no": "2020/1"}):
        calls.clear()
        await _research(GOT, calls).search("kira tahliye", **kwargs)
        assert calls == []
    for query in ("kira OR tahliye", "kira -tahliye"):  # saf AND değil
        calls.clear()
        await _research(GOT, calls).search(query)
        assert calls == []


@pytest.mark.asyncio
async def test_research_alternatives_do_not_chain_relaxation_and_partial_is_reported():
    calls = []
    out = await _research(None, calls).search("kira tahliye", alternatif_sorgular=["konut tahliye", "ihtiyaç tahliye"])
    assert len(calls) == 1 and out["results"] == [] and "relaxed" not in out  # 2 alternatif + özgün: gevşetme yalnız bir kez
    calls.clear()
    partial = {"attempts": [{"query": "q", "asama": "canli", "error": "X"}], "partial": True, "partial_warnings": ["eksik"]}
    out = await _research(partial, calls).search("kira tahliye")
    assert out["partial"] is True and out["errors"]["gevsetme"] and "eksik" in out["warnings"]


# ---------- uçtan uca: ictihat_ara aracı, yerel aşama (geçici arşiv) ----------
from fastmcp import Client, FastMCP  # noqa: E402
from test_semantic import FakeEncoder, _app, sem, world  # noqa: E402,F401


@pytest.mark.asyncio
async def test_ictihat_ara_zero_result_relaxes_on_local_archive_and_marks_rows(world):
    idx, ids, vecs, sdir, tmp = world
    app = _app(tmp, idx, sem.SemanticIndex(sdir), FakeEncoder({}))
    async with Client(app) as client:
        out = (await client.call_tool("ictihat_ara", {"query": "kira davası zzbulunmaz", "limit": 5})).data
        assert out["relaxed"] is True and out["relaxation"]["asama"] == "yerel"
        assert out["relaxation"]["dropped_terms"] == ["zzbulunmaz"] and out["original_query"] == "kira davası zzbulunmaz"
        assert {r["id"] for r in out["results"]} == {"yargitay:t1", "yargitay:t5"}
        assert all(r["kelime_azaltma"] is True for r in out["results"])
        assert any("doğrulayın" in w for w in out["warnings"])
        # Sonuç varsa gevşetme hiç çalışmaz: çıktı eskisiyle aynı (relaxed alanı yok).
        normal = (await client.call_tool("ictihat_ara", {"query": "kira tahliye", "limit": 5})).data
        assert "relaxed" not in normal and normal["results"]
        # Operatörlü sorgu gevşetilmez.
        orq = (await client.call_tool("ictihat_ara", {"query": "zzbulunmaz OR zzyok", "limit": 5})).data
        assert "relaxed" not in orq and orq["results"] == []


# ---------- kontrolcü bulguları (0.4.33) ----------
def test_local_stage_skipped_when_little_time_left_and_reports_it():
    f = Fakes(left=30.0, counts={})  # yerel için <35 sn: atlanır; canlı için ≥20 sn: denenir
    out = f.run()
    assert f.local_calls == [] and f.live_calls and "Yerel gevşetme için süre" in out["partial_warnings"][0]


def test_ek_toleransi_rows_are_not_marked_kelime_azaltma_and_has_more_warns():
    class F(Fakes):
        async def local(self, items):
            return {"results": [{"id": "a", "ek_toleransi": True}, {"id": "b"}], "dropped_terms": ["x"], "relaxed": True,
                    "has_more": True, "warnings": []}

    out = F().run()
    assert "kelime_azaltma" not in out["results"][0] and out["results"][1]["kelime_azaltma"] is True
    assert out["relaxation"]["has_more"] is True and any("Daha fazla sonuç olabilir" in w for w in out["warnings"])


def test_warning_text_when_only_word_dropped_has_no_unquote_claim():
    f = Fakes(counts={"a": 1, "b": 2, "c": 3}, live_by_query={"a b": [{"id": "x"}]})
    out = f.run(items=["a", "b", "c"], kaynak="canli")  # çıplak kelimeler: tırnak yok, yalnız kelime çıkarılır
    assert out["results"][0]["gevsetme"] == "kelime_azaltma" and out["relaxation"]["tirnaksiz"] is False
    assert "tırnakları" not in out["warnings"][0] and "'c' çıkarıldı" in out["warnings"][0]


class LiveSpy:
    def __init__(self, rows=None, error=None):
        self.calls, self.rows, self.error = [], rows or [], error

    async def __call__(self, q, **kw):
        self.calls.append((q, kw))
        if self.error:
            raise self.error
        return {"results": self.rows}


@pytest.mark.asyncio
async def test_research_skips_relaxation_on_live_failure_or_partial():
    calls = []

    async def relax(items, **kw):
        calls.append(items)
        return GOT

    for live in (LiveSpy(error=TimeoutError()),):
        r = await Research(Idx(), live, relax=relax).search("kira tahliye")
        assert calls == [] and r["partial"] and "relaxed" not in r

    async def partial_live(q, **kw):
        return {"results": [], "partial": True}

    await Research(Idx(), partial_live, relax=relax).search("kira tahliye")
    assert calls == []


@pytest.mark.asyncio
async def test_research_en_yeni_and_birlesik_pass_kaynak_to_relax():
    seen = []

    async def relax(items, *, kaynak, args, live_args, deadline):
        seen.append((kaynak, live_args["order"], args["order"]))

    await Research(Idx(), LiveSpy(), relax=relax).search("kira tahliye", guncellik="en_yeni")
    await Research(Idx(), LiveSpy(), relax=relax).search("kira tahliye", kaynak="birlesik")
    assert seen == [("canli", "tarih", "tarih"), ("birlesik", "alaka", "alaka")]


@pytest.mark.asyncio
async def test_ictihat_ara_live_stage_end_to_end_keeps_requested_order(world):
    """Yerel arşivde de sonuç yok → canlıda tırnaksız sorgu; sıralama özgün isteğe (alaka) uyar, satırlar işaretli."""
    idx, ids, vecs, sdir, tmp = world
    calls = []

    class Live:
        async def search(self, q, **kw):
            calls.append((q, kw.get("order")))
            # tırnaklı (özgün) sorgu sonuçsuz; tırnaksız (gevşetilmiş) sorgu sonuç verir
            return {"results": [] if '"' in q else [{"id": "yargitay:live1", "court": "9. HD", "karar_tarihi": "2026-01-01"}]}

        async def call(self, *a, **kw):
            return {}

    from hukuki_mcp.cache import IctihatCache
    from hukuki_mcp.tools_v2 import register
    app = FastMCP("t")
    register(app, IctihatCache(tmp / "c.sqlite"), idx, Live(), semantic=sem.SemanticIndex(sdir), encoder=FakeEncoder({}))
    async with Client(app) as client:
        out = (await client.call_tool("ictihat_ara", {"query": '"zz yok bir" "zz yok iki" "zz yok üç"', "limit": 5})).data
    assert '"' in calls[0][0] and calls[0][1] == "tarih"  # özgün sorgu: otomatik mod canlıyı tarih sıralı kontrol eder
    live_relaxed = calls[1:]
    assert live_relaxed and all('"' not in q and order == "alaka" for q, order in live_relaxed)  # gevşetilmiş: özgün sıralama
    assert len(live_relaxed) <= 2 and out["sort"] == "alaka" and out["relaxed"] is True
    assert out["relaxation"]["asama"] == "canli" and out["results"][0]["gevsetme"] == "tirnaksiz"

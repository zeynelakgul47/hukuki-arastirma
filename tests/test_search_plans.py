"""Arama stratejileri (tarih-önde / FTS-önde) eski tek-sorgu davranışıyla aynı sonucu vermeli."""

import itertools

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from hukuki_mcp.index import SOURCES, ArchiveIndex
from hukuki_mcp.query import compile_query, court_matches, court_prefilter

COURTS = {"yargitay": ["9. Hukuk Dairesi", "19. Hukuk Dairesi", "3. Ceza Dairesi"], "danistay": ["4. Daire", "Vergi Dava Daireleri Kurulu"],
          "emsal": ["İstanbul Bölge Adliye Mahkemesi 3. Hukuk Dairesi", "Ankara 2. Asliye Hukuk Mahkemesi"]}
WORDS = ["kira", "tahliye", "tazminat", "vergi", "ıslah"]


@pytest.fixture(scope="module")
def idx(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("plans")
    for source, courts in COURTS.items():
        d = tmp / "input" / source
        d.mkdir(parents=True)
        rows = []
        for i in range(36):
            # Çoğu belge aynı güne düşsün: eşit tarihte id sırası sınanır.
            day = f"{2018 + i % 6}-0{1 + i % 3}-1{i % 2}" if i % 17 else ""  # bazı kayıtlar tarihsiz ("" mirror böyle yazabilir)
            rows.append({"id": f"{source}:{i:03d}", "source": source, "document_id": str(i), "court": courts[i % len(courts)],
                         "esas_no": f"{2018 + i % 6}/{i}", "karar_no": f"{2018 + i % 6}/{i + 1}", "karar_tarihi": day,
                         "text": " ".join(WORDS[j] for j in range(len(WORDS)) if (i >> j) & 1 or j == i % 5) + " karar",
                         "mevzuat_atif": []})
        pq.write_table(pa.Table.from_pylist(rows), d / "train.parquet")
    index = ArchiveIndex(tmp / "idx.sqlite")
    index.build(tmp / "input", progress=lambda _: None)
    return index


def reference(index, query, sources, court, start, end, order, page, limit, esas_no="", karar_no=""):
    """Eski tek-sorgu davranışı (FTS JOIN docs, düz ORDER BY) — doğruluk ölçütü."""
    where, args = ["body_fts MATCH ?"], [compile_query(query)]
    if sources:
        where.append("d.source IN (" + ",".join("?" for _ in sources) + ")")
        args += list(sources)
    if court:
        hint = court_prefilter(court)
        if hint:
            where.append("instr(d.court_fold,?)>0")
            args.append(hint)
        where.append("court_match(d.court,?)")
        args.append(court)
    for column, value in (("esas_no", esas_no), ("karar_no", karar_no)):
        if value:
            where.append("d." + column + "=?")
            args.append(value)
    if start:
        where.append("d.karar_tarihi>=?")
        args.append(start)
    if end:
        where.append("d.karar_tarihi<=?")
        args.append(end)
    sort = "d.karar_tarihi DESC,d.id" if order == "tarih" else "body_fts.rank"
    sql = ("SELECT d.id FROM body_fts JOIN docs d ON d.rowid=body_fts.rowid WHERE " + " AND ".join(where)
           + f" ORDER BY {sort}" + (",d.id" if order == "alaka" else "") + " LIMIT ? OFFSET ?")
    with index.connect() as con:
        con.create_function("court_match", 2, lambda c, w: court_matches(c, w), deterministic=True)
        rows = con.execute(sql, [*args, limit + 1, (page - 1) * limit]).fetchall()
    return [r[0] for r in rows]


CASES = list(itertools.product(
    ["kira", "tahliye tazminat", "kira OR vergi", '"kira" NOT ıslah', "karar"],
    [None, ["yargitay"], ["yargitay", "emsal"]],
    ["", "9. Hukuk Dairesi", "3. Hukuk Dairesi"],
    [("", ""), ("2020-01-01", ""), ("", "2021-12-31"), ("2019-01-01", "2020-12-31")],
    ["alaka", "tarih"],
    [(1, 5), (2, 5), (1, 50)],
))


@pytest.mark.parametrize("rare_limit,narrow_limit", [(20000, 0), (1, 10**9), (1, 0)])
# (20000,_): nadir-terim yolu; (1,10**9): tarih-önde + FTS-önde üyelik; (1,0): tarih-önde + geniş-aralık düz yol
def test_every_strategy_matches_the_single_query_reference(idx, monkeypatch, rare_limit, narrow_limit):
    monkeypatch.setattr("hukuki_mcp.index.RARE_FTS_MATCHES", rare_limit)
    monkeypatch.setattr("hukuki_mcp.index.NARROW_DATE_DOCS", narrow_limit)
    assert set(COURTS) <= set(SOURCES)
    checked = 0
    for query, sources, court, (start, end), order, (page, limit) in CASES:
        got = idx.search(query, sources=sources, court=court, start=start, end=end, order=order, page=page, limit=limit)
        ids = [r["id"] for r in got["results"]]
        want = reference(idx, query, sources, court, start, end, order, page, limit)
        if order == "alaka":
            # rank eşitliğinde sıra SQLite'a bağlı: küme ve sayfa boyutu aynı olmalı, tarih sırasında sıra da.
            full = reference(idx, query, sources, court, start, end, order, 1, 10000)
            assert set(ids) <= set(full) and len(set(ids)) == len(ids)
            assert len(ids) == min(max(len(full) - (page - 1) * limit, 0), limit)
            assert got["has_more"] == (len(full) > page * limit)
            if page == 1 and len(full) <= limit:
                assert set(ids) == set(full)  # tüm küme sayfaya sığıyorsa küme birebir aynı
        else:
            assert ids == want[:limit], (query, sources, court, start, end, page, limit)
            assert got["has_more"] == (len(want) > limit)
        checked += 1
    assert checked == len(CASES) > 1000


def test_date_first_and_fts_first_plans_use_the_intended_driver(idx):  # rare=False: büyük-küme stratejileri
    for kw, expect in [
        (dict(order="tarih"), "docs_date"),
        (dict(order="alaka", start="2020-01-01"), "body_fts"),
    ]:
        sql, params = idx._search_sql(compile_query("kira"), ["yargitay"], "", "", "", kw.get("start", ""), "", kw["order"], 1, 5)
        with idx.connect() as con:
            con.create_function("court_match", 2, lambda c, w: True)
            plan = " ".join(r[3] for r in con.execute("EXPLAIN QUERY PLAN " + sql, params))
        assert expect in plan, plan


@pytest.mark.parametrize("rare_limit", [20000, 1])
def test_docket_with_fts_matches_reference_and_duplicate_sources_do_not_repeat(idx, monkeypatch, rare_limit):
    monkeypatch.setattr("hukuki_mcp.index.RARE_FTS_MATCHES", rare_limit)
    checked = 0
    for query, esas, karar, sources, court, (start, end), order in itertools.product(
        ["kira", "karar", "tazminat OR vergi"], ["", "2018/0", "2020/6", "2019/99"], ["", "2018/1", "2021/7"],
        [None, ["yargitay"], ["yargitay", "yargitay", "emsal"]], ["", "9. Hukuk Dairesi"], [("", ""), ("2019-01-01", "")], ["alaka", "tarih"],
    ):
        if not (esas or karar):
            continue
        got = idx.search(query, sources=sources, court=court, start=start, end=end, order=order, esas_no=esas, karar_no=karar, limit=50)
        ids = [r["id"] for r in got["results"]]
        want = reference(idx, query, sorted(set(sources)) if sources else sources, court, start, end, order, 1, 50, esas, karar)
        assert len(ids) == len(set(ids)), "yinelenen sonuç"
        assert ids == want[:50] if order == "tarih" else set(ids) == set(want[:50]), (query, esas, karar, sources, court, start, order)
        checked += 1
    assert checked > 400


@pytest.mark.parametrize("rare_limit,narrow_limit", [(20000, 0), (1, 10**9), (1, 0)])
def test_pages_are_disjoint_and_cover_the_full_set(idx, monkeypatch, rare_limit, narrow_limit):
    monkeypatch.setattr("hukuki_mcp.index.RARE_FTS_MATCHES", rare_limit)
    monkeypatch.setattr("hukuki_mcp.index.NARROW_DATE_DOCS", narrow_limit)
    for order, start in itertools.product(["alaka", "tarih"], ["", "2019-01-01"]):
        full = set(reference(idx, "karar", None, "", start, "", order, 1, 10000))
        seen = []
        for page in range(1, 40):
            r = idx.search("karar", start=start, order=order, page=page, limit=5)
            seen += [x["id"] for x in r["results"]]
            if not r["has_more"]:
                break
        assert len(seen) == len(set(seen)) and set(seen) == full, (order, start)


def test_docket_path_is_driven_by_the_docket_index(idx):
    for esas, karar, expect in [("2018/0", "", "docs_docket"), ("", "2018/1", "docs_karar"), ("2018/0", "2018/1", "docs_docket")]:
        for order in ("alaka", "tarih"):
            sql, params = idx._search_sql(compile_query("kira"), None, "", esas, karar, "", "", order, 1, 5)
            assert ("0 AS score" in sql) == (order == "tarih")  # tarih sırasında rank hesaplanmaz
            with idx.connect() as con:
                plan = " ".join(r[3] for r in con.execute("EXPLAIN QUERY PLAN " + sql, params))
            assert expect in plan, plan

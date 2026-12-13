import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from hukuki_mcp.index import ArchiveIndex
from hukuki_mcp.query import compile_query


@pytest.fixture
def corpus(tmp_path):
    root = tmp_path / "input" / "yargitay"
    root.mkdir(parents=True)
    rows = []
    for i, body in enumerate(
        [
            "ISLAH zamanaşımı eski karar",
            "Kira tahliye taahhüdü geçerlilik şartları",
            "Kira borcu ödenmiştir",
        ]
    ):
        rows.append(
            {
                "id": f"yargitay:{i}",
                "source": "yargitay",
                "document_id": str(i),
                "court": "9. Hukuk Dairesi",
                "esas_no": f"{2010 + i}/1",
                "karar_no": f"{2010 + i}/2",
                "karar_tarihi": f"{2010 + i}-01-01",
                "text": body,
                "mevzuat_atif": ["6098/352"],
            }
        )
    pq.write_table(pa.Table.from_pylist(rows), root / "train.parquet", row_group_size=2)
    return root.parent, ArchiveIndex(tmp_path / "idx.sqlite")


def test_resume_retrieval_and_filters(corpus):
    root, idx = corpus
    idx.build(root, batch_size=1, max_batches=1, progress=lambda _: None)
    assert idx.status()["indexed"] == 1
    idx.build(root, batch_size=2, progress=lambda _: None)
    assert idx.status()["indexed"] == 3 and idx.status()["complete"]
    idx.build(root, progress=lambda _: None)
    assert idx.status()["indexed"] == 3
    r = idx.search("ıslah")
    assert r["results"][0]["id"] == "yargitay:0"
    assert idx.search("kira", start="2012-01-01")["results"][0]["id"] == "yargitay:2"
    assert idx.search("kira NOT tahliye")["results"][0]["id"] == "yargitay:2"
    assert len(idx.search("kira OR ıslah")["results"]) == 3
    assert idx.search('"tahliye taahhüdü"')["results"][0]["id"] == "yargitay:1"
    assert idx.search("", esas_no="2010/1")["results"][0]["id"] == "yargitay:0"
    hit = idx.search("taahhüdü")["results"][0]
    doc = idx.get(hit["id"])
    snippet = hit["snippet"]
    assert doc["text"][snippet["start"] : snippet["end"]] == snippet["text"]


def test_changed_source_rejected(corpus):
    root, idx = corpus
    idx.build(root, progress=lambda _: None)
    file = next(root.glob("*/*.parquet"))
    file.touch()
    with pytest.raises(RuntimeError, match="Kaynak değişmiş"):
        idx.build(root)


@pytest.mark.parametrize(
    "query", ["-tahliye", "kira AND", "(kira", "kira)", '"a', "a*"]
)
def test_bad_queries(query):
    with pytest.raises(ValueError):
        compile_query(query)


def test_live_query_strips_punctuation_but_local_keeps_it():
    live = compile_query("\"İİK'nın 36. maddesi\" hacizli", local=False)
    assert live == '("İİK nın 36 maddesi" AND "hacizli")'
    assert "'" not in live and "." not in live
    assert compile_query("2023/123", local=False) == '"2023 123"'
    assert "36." in compile_query("\"İİK 36. maddesi\"")  # yerel yol değişmez


def test_live_query_drops_punctuation_only_terms_and_reports_change():
    changed = []
    assert compile_query("TBK m. 49 – tazminat", local=False, changed=changed) == '((("TBK" AND "m") AND "49") AND "tazminat")'
    assert changed
    assert compile_query("x / y", local=False) == '("x" AND "y")'
    assert compile_query("kira -tahliye", local=False) == '("kira" NOT "tahliye")'
    clean = []
    compile_query("kira tahliye", local=False, changed=clean)
    assert clean == []  # değişmeyen sorguda not yok
    assert compile_query("İstanbul", local=False) == '"İstanbul"'  # ayrık İ birleştirilir


def test_live_query_without_any_word_rejected_clearly():
    for q in ("...", "– /", "()"):
        with pytest.raises(ValueError, match="harf veya rakam"):
            compile_query(q, local=False)


def test_tolerant_fts_builds_prefix_query_internally():
    from hukuki_mcp.query import tolerant_fts

    fts, shown, snippet = tolerant_fts(["icra mahkemesi", "yıkım", "kira", "2023/45", "İCRA"])
    # çok sözcüklü öğe: sözcük başına kök-önek + sıralı öbek; ≤4 harf, künye ve rakamlı sözcük birebir
    assert fts == '"icra" + "mahke"* AND "yıkı"* AND "kira" AND "2023/45" AND "icra"'
    assert shown["icra mahkemesi"] == "icra mahke*" and shown["yıkım"] == "yıkı*" and shown["kira"] == "kira"
    assert snippet == '"icra" "mahke" "yıkı" "kira" "2023/45" "icra"'
    # özet sorgusu tırnaklı olduğundan parantez/tire içeren kök compile_query'yi bozmaz
    from hukuki_mcp.query import passages
    assert passages("madde 4) ödeme", tolerant_fts(["madde 4)", "-"])[2])  # ValueError fırlatmaz
    # ı/i katlanmaz (indeks de katlamıyor); büyük İ/I Türkçe küçültülür
    assert tolerant_fts(["ISLAHIN"])[0] == '"ıslah"*'
    # hiçbir sözcük kısalmıyorsa tolerans anlamsız
    assert tolerant_fts(["kira", "tahl"]) is None
    assert tolerant_fts(['a"b']) is None
    # kullanıcı yolu değişmedi: `*` hâlâ reddedilir
    with pytest.raises(ValueError):
        compile_query('"yıkı"*')

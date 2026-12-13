from pathlib import Path

from hukuki_mcp.cache import IctihatCache


def test_put_get_and_fts(tmp_path: Path):
    cache = IctihatCache(tmp_path / "t.sqlite")
    assert cache.get_ictihat("d1") is None
    cache.put_ictihat(
        "d1",
        "Etkin pişmanlık hükümleri uygulandı.",
        {"esas": "2020/1"},
        birim_adi="9. Hukuk Dairesi",
        esas_no="2020/1",
        karar_no="2020/2",
        tags=["ornek"],
    )
    hit = cache.get_ictihat("d1")
    assert hit["cache_hit"] is True
    assert "pişmanlık" in hit["markdown"]
    assert hit["birim_adi"] == "9. Hukuk Dairesi"
    assert "ornek" in hit["tags"]
    rows = cache.search_fts("pişmanlık")
    assert rows and rows[0]["document_id"] == "d1"
    ozet = cache.daire_ozet()
    assert ozet[0]["birim_adi"] == "9. Hukuk Dairesi"
    assert cache.list_by_tag("ornek")[0]["document_id"] == "d1"


def test_mevzuat_hash_change(tmp_path: Path):
    cache = IctihatCache(tmp_path / "t.sqlite")
    assert cache.remember_mevzuat("m1", "6098", "TBK", "aaa") is None
    prev = cache.remember_mevzuat("m1", "6098", "TBK", "bbb")
    assert prev == "aaa"


def test_search_metadata_does_not_erase_full_text_or_hash(tmp_path):
    cache = IctihatCache(tmp_path / "cache.sqlite")
    cache.put_ictihat(
        "1",
        "Kararın ıslah hakkındaki tam metni",
        {"source_url": "https://example.org/1"},
        tags=["tag"],
    )
    before = cache.get_ictihat("1")
    cache.put_ictihat("1", "", {"esasNo": "2010/1"})
    after = cache.get_ictihat("1")
    assert (
        after["markdown"] == before["markdown"]
        and after["fetched_at"] == before["fetched_at"]
    )
    assert after["metadata"]["source_url"] == before["metadata"][
        "source_url"
    ] and after["tags"] == ["tag"]
    assert cache.search_fts("ıslah")
    cache.remember_mevzuat("2", "6098", "TBK", "old")
    cache.remember_mevzuat("2", "6098", "TBK", None)
    assert cache.remember_mevzuat("2", None, None, "new") == "old"

"""Anlamsal/karma arama: dizin (süzgeç, ön eleme, nesil), arsiv_ara birleşimi, dürüst kapsam/uyarılar. Sahte 768-d vektörlerle."""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from fastmcp import Client, FastMCP

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import hukuki_mcp.semantic as sem  # noqa: E402
from deploy import manage  # noqa: E402
from deploy.manage import digest  # noqa: E402
from hukuki_mcp.cache import IctihatCache  # noqa: E402
from hukuki_mcp.index import ArchiveIndex  # noqa: E402
from hukuki_mcp.tools_v2 import register  # noqa: E402
from test_acil_0414 import StructuredLive  # noqa: E402

DIM = sem.DIM
SOURCES = ["aym_bb", "aym_norm", "danistay", "emsal", "yargitay"]

DOCS = [  # id, daire, tarih, metin
    ("yargitay:t1", "9. Hukuk Dairesi", "2026-03-01", "kira alacağı ve tahliye davası", "2026/33", "2026/77"),
    ("yargitay:t2", "1. Hukuk Dairesi", "2026-02-01", "kiracının evi boşaltması istemi", "2026/10", "2026/11"),
    ("yargitay:t3", "11. Hukuk Dairesi", "2026-01-15", "ticari şirket ortaklık uyuşmazlığı", "2026/20", "2026/21"),
    ("yargitay:t4", "9. Hukuk Dairesi", "2025-05-01", "işçi alacağı fazla mesai ücreti", "2025/5", "2025/6"),
    ("yargitay:t5", "9. Hukuk Dairesi", "2024-04-01", "kira bedelinin tespiti davası", "2024/7", "2024/8"),
    ("danistay:d1", "3. Daire", "2026-03-05", "imar planı iptal davası", "2026/1", "2026/2"),
]


def _vectors(n):
    rng = np.random.default_rng(7)
    vec = rng.normal(size=(n, DIM)).astype(np.float32)
    return vec / np.linalg.norm(vec, axis=1, keepdims=True)


def _near(vec, noise=0.15, seed=1):
    rng = np.random.default_rng(seed)
    out = vec + noise * rng.normal(size=DIM).astype(np.float32) / np.sqrt(DIM)
    return (out / np.linalg.norm(out)).astype(np.float32)


def _archive(tmp_path):
    root = tmp_path / "input" / "yargitay"
    root.mkdir(parents=True)
    rows = [{"id": i, "source": i.split(":")[0], "document_id": i.split(":")[1], "court": c, "esas_no": e, "karar_no": k,
             "karar_tarihi": d, "text": t, "mevzuat_atif": []} for i, c, d, t, e, k in DOCS]
    rows += [{"id": f"yargitay:n{n}", "source": "yargitay", "document_id": f"n{n}", "court": "2. Ceza Dairesi",
              "esas_no": f"2020/{n}", "karar_no": f"2020/{n + 50}", "karar_tarihi": "2020-01-01",
              "text": f"hırsızlık suçu {n}", "mevzuat_atif": []} for n in range(4)]
    pq.write_table(pa.Table.from_pylist(rows), root / "train.parquet")
    idx = ArchiveIndex(tmp_path / "idx.sqlite")
    idx.build(root.parent, progress=lambda _: None)
    return idx, [r["id"] for r in rows]


def _write_index(directory: Path, idx, ids, vecs, *, split=None, text_len_override=None, generation=1, dates=None,
                 source_override=None, probe=None, short_aux=False):
    """compact çıktısıyla aynı düzen: tek ya da birden çok segment."""
    directory.mkdir(parents=True, exist_ok=True)
    scale = np.maximum(np.abs(vecs).max(axis=0) / 127.0, 1e-6).astype(np.float32)
    q8 = np.clip(np.rint(vecs / scale), -127, 127).astype(np.int8)
    rows = idx.get_many(ids)
    courts = sorted({rows[i]["court"] for i in ids})
    meta = {
        "id": np.array(ids),
        "date": np.array([(dates or {}).get(i, int(rows[i]["karar_tarihi"].replace("-", ""))) for i in ids], np.int32),
        "source": np.array([(source_override or {}).get(i, SOURCES.index(i.split(":")[0])) for i in ids], np.uint8),
        "court": np.array([courts.index(rows[i]["court"]) for i in ids], np.uint16),
        "text_len": np.array([(text_len_override or {}).get(i, rows[i]["text_len"]) for i in ids], np.int32),
    }
    bounds = split or [len(ids)]
    segments, start = [], 0
    for n, end in enumerate(bounds):
        name = f"seg{n}"
        folder = directory / "segments" / name
        folder.mkdir(parents=True)
        np.save(folder / "head.npy", q8[start:end, :sem.HEAD])
        np.save(folder / "tail.npy", q8[start:end, sem.HEAD:])
        for key, array in meta.items():
            part = array[start:end]
            np.save(folder / f"{key}.npy", part[:-1] if (short_aux and key == "date") else part)
        segments.append({"name": name, "rows": end - start,
                         "sha256": {key: digest(folder / f"{key}.npy")
                                    for key in ("head", "tail", "date", "source", "court", "text_len", "id")}})
        start = end
    np.save(directory / "scale.npy", scale)
    (directory / "courts.json").write_text(json.dumps(courts), encoding="utf-8")
    (directory / "sources.json").write_text(json.dumps(SOURCES), encoding="utf-8")
    (directory / "manifest.json").write_text(json.dumps({
        "model": "google/embeddinggemma-300m", "revision": "test", "dim": DIM, "quant": "int8-per-dim-scale", "layout": "head256-tail512",
        "generation": generation, "segments": segments, "frontier_date": 20260101, "newest_date": 20260305,
        "extra_documents": 3, "truncation": "ilk 376 + son 128 jeton", "snapshot_at": "2026-10-21T19:00:00",
        "q_prefix": "", "probe": probe,
        "aux_sha256": {name: digest(directory / name) for name in ("scale.npy", "courts.json", "sources.json")}}),
        encoding="utf-8")
    return courts


class FakeEncoder:
    prefix = ""

    def __init__(self, mapping):
        self.mapping, self.calls = mapping, []

    def encode(self, text):
        self.calls.append(text)
        return self.mapping[text]


@pytest.fixture
def world(tmp_path):
    idx, ids = _archive(tmp_path)
    vecs = _vectors(len(ids))
    sdir = tmp_path / "semantic"
    _write_index(sdir, idx, ids, vecs, split=[4, len(ids)])
    return idx, ids, vecs, sdir, tmp_path


def _app(tmp_path, idx, semantic, encoder):
    app = FastMCP("t")
    register(app, IctihatCache(tmp_path / "c.sqlite"), idx, StructuredLive({}), semantic=semantic, encoder=encoder)
    return app


# ---------- dizin ----------
def test_ranking_across_segments_and_filters(world):
    idx, ids, vecs, sdir, _ = world
    index = sem.SemanticIndex(sdir)
    assert index.status()["ready"] and index.status()["indexed"] == len(ids)
    q = _near(vecs[ids.index("yargitay:t2")])
    assert index.search(q, top=3)[0]["id"] == "yargitay:t2"
    assert {h["id"] for h in index.search(q, sources=["danistay"], top=10)} == {"danistay:d1"}
    # "1. Hukuk" 11. Hukuk Dairesi'ni getirmez (kelime sınırı)
    only = index.search(q, court="1. Hukuk Dairesi", top=10)
    assert [h["id"] for h in only] == ["yargitay:t2"]
    dated = index.search(q, start="2026-01-01", end="2026-02-28", top=10)
    assert {h["id"] for h in dated} == {"yargitay:t2", "yargitay:t3"}
    assert index.search(q, start="2030-01-01", top=10) == []


def test_invalid_date_is_excluded_when_a_date_filter_is_given(tmp_path):
    idx, ids = _archive(tmp_path)
    vecs = _vectors(len(ids))
    sdir = tmp_path / "semantic"
    _write_index(sdir, idx, ids, vecs, dates={"yargitay:t4": 0})
    index = sem.SemanticIndex(sdir)
    q = _near(vecs[ids.index("yargitay:t4")])
    assert index.search(q, top=1)[0]["id"] == "yargitay:t4"
    assert all(h["id"] != "yargitay:t4" for h in index.search(q, end="2030-01-01", top=20))


def test_coarse_prefilter_path_finds_the_target(world, monkeypatch):
    idx, ids, vecs, sdir, _ = world
    monkeypatch.setattr(sem, "DIRECT_LIMIT", 0)
    monkeypatch.setattr(sem, "CAND_MIN", 4)
    monkeypatch.setattr(sem, "CAND_FRACTION", 0.0)
    index = sem.SemanticIndex(sdir)
    for target in ("yargitay:t1", "yargitay:t5", "danistay:d1"):
        assert index.search(_near(vecs[ids.index(target)]), top=3)[0]["id"] == target


def test_generation_swap_and_mismatch_closes(world):
    idx, ids, vecs, sdir, _ = world
    index = sem.SemanticIndex(sdir)
    first = index.state()
    assert first.manifest["generation"] == 1
    manifest = json.loads((sdir / "manifest.json").read_text(encoding="utf-8"))
    manifest["generation"] = 2
    (sdir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    assert index.state().manifest["generation"] == 2 and first.manifest["generation"] == 1  # eski nesil bozulmaz
    manifest["dim"] = 384  # uyumsuz manifest: sessiz yanlış sonuç yerine kapanır
    (sdir / "manifest.json").write_text(json.dumps(manifest) + " ", encoding="utf-8")
    assert index.status()["ready"] is False and "semantic_manifest_mismatch" in index.status()["error"]
    with pytest.raises(sem.SemanticError):
        index.search(_near(vecs[0]))


def test_missing_directory_is_not_ready(tmp_path):
    assert sem.SemanticIndex(tmp_path / "yok").status() == {"ready": False, "indexed": 0}


# ---------- arsiv_ara ----------
@pytest.mark.asyncio
async def test_default_behaviour_unchanged_without_soru(world):
    idx, ids, vecs, sdir, tmp = world
    app = _app(tmp, idx, sem.SemanticIndex(sdir), FakeEncoder({}))
    async with Client(app) as client:
        out = (await client.call_tool("arsiv_ara", {"kelimeler": ["kira"], "limit": 5})).data
        assert "semantic" not in out and "yontem" not in out
        assert {r["id"] for r in out["results"]} == {"yargitay:t1", "yargitay:t5"}
        with pytest.raises(Exception):
            await client.call_tool("arsiv_ara", {})


@pytest.mark.asyncio
async def test_hybrid_semantic_finds_paraphrase_and_labels_sources(world):
    idx, ids, vecs, sdir, tmp = world
    soru = "kiracı kirayı ödemedi evi boşaltma"
    enc = FakeEncoder({soru: _near(vecs[ids.index("yargitay:t2")])})  # "boşaltması" kelimesi FTS'te yok
    app = _app(tmp, idx, sem.SemanticIndex(sdir), enc)
    async with Client(app) as client:
        out = (await client.call_tool("arsiv_ara", {"kelimeler": ["kira"], "soru": soru, "limit": 5})).data
    assert out["yontem"] == "karma"
    by_id = {r["id"]: r for r in out["results"]}
    assert by_id["yargitay:t2"]["eslesme"] == ["anlamsal"]  # kelime araması bulamazdı
    assert "kelime" in by_id["yargitay:t1"]["eslesme"]
    block = out["semantic"]
    assert block["partial"] is True and "2026-01-01" in block["coverage_note"]  # start yok → eski dönem kapsam dışı uyarısı
    assert "hukuki isabet değildir" in block["note"]


@pytest.mark.asyncio
async def test_semantic_only_and_automatic_mode_and_window_check(world):
    idx, ids, vecs, sdir, tmp = world
    soru = "fazla çalışma karşılığı ödenmedi"
    enc = FakeEncoder({soru: _near(vecs[ids.index("yargitay:t4")])})
    app = _app(tmp, idx, sem.SemanticIndex(sdir), enc)
    async with Client(app) as client:
        out = (await client.call_tool("arsiv_ara", {"soru": soru, "limit": 3})).data  # otomatik → anlamsal
        assert out["yontem"] == "anlamsal" and out["results"][0]["id"] == "yargitay:t4"
        late = (await client.call_tool("arsiv_ara", {"soru": soru, "start": "2026-01-01", "limit": 3})).data
        assert all(r["karar_tarihi"] >= "2026-01-01" for r in late["results"])
        assert "öncesi" not in late["semantic"]["coverage_note"]  # aralık kapsam sınırının içinde
        # ama dizin bir anlık görüntü: sonradan arşive giren kararlar taranmaz → üst düzeyde kısmi + uyarı (28.10.2026)
        assert late["partial"] is True and any("anlık görüntüsüdür" in w for w in late["warnings"])
        with pytest.raises(Exception):
            await client.call_tool("arsiv_ara", {"soru": soru, "limit": 30, "page": 2})  # sayfa×limit ≤ 50


def test_sentence_snippet_query_keeps_only_safe_words():
    from hukuki_mcp.query import compile_query, sentence_snippet_query

    q = sentence_snippet_query('Kiracı "kirayı" ödemedi (3 ay) AND evi boşaltma* mümkün mü? ~ ve de')
    assert q == "Kiracı kirayı ödemedi 3 evi boşaltma mümkün"  # kısa sözcükler/operatör/işaretler düşer, sayı kalır
    assert compile_query(q)  # snippet için derlenebilir
    assert sentence_snippet_query("?! ~ *") == ""
    assert len(sentence_snippet_query(" ".join(f"kelime{i}" for i in range(200))).split()) == 40
    long_q = sentence_snippet_query(" ".join("a" * 300 + str(i) for i in range(20)))  # çok uzun sözcükler
    assert len(long_q) <= 1500 and compile_query(long_q)


@pytest.mark.asyncio
@pytest.mark.parametrize("yontem", ["anlamsal", "karma"])
async def test_question_with_punctuation_does_not_break_semantic_snippets(world, yontem):
    """08.11.2026: '?' (ve tırnak/parantez/*/~) içeren doğal soru cümlesi anlamsal aramayı semantic_failed ile düşürüyordu."""
    idx, ids, vecs, sdir, tmp = world
    soru = 'Fazla çalışma karşılığı ödenmedi, "tanık" (bordro) dinlenir mi? *~'
    enc = FakeEncoder({soru: _near(vecs[ids.index("yargitay:t4")])})
    app = _app(tmp, idx, sem.SemanticIndex(sdir), enc)
    args = {"soru": soru, "yontem": yontem, "limit": 3}
    if yontem == "karma":
        args["kelimeler"] = ["fazla mesai"]  # t4 metninde geçer; yoksa karma birleştirme anlamsal sonucu geriye atar
    async with Client(app) as client:
        out = (await client.call_tool("arsiv_ara", args)).data
    assert not any("semantic_failed" in str(w) for w in out.get("warnings", []))
    assert out.get("error") is None
    assert "yargitay:t4" in [r["id"] for r in out["results"]]


@pytest.mark.asyncio
async def test_exact_docket_stays_first_in_hybrid(world):
    idx, ids, vecs, sdir, tmp = world
    soru = "kira tahliye"
    enc = FakeEncoder({soru: _near(vecs[ids.index("yargitay:t5")])})  # anlamsal ilk sonuç t5, künye t1
    app = _app(tmp, idx, sem.SemanticIndex(sdir), enc)
    async with Client(app) as client:
        out = (await client.call_tool("arsiv_ara", {"kelimeler": ["2026/33"], "soru": soru, "limit": 5})).data
    assert out["results"][0]["id"] == "yargitay:t1" and out["results"][0]["eslesme"] == ["kunye"]
    assert out["docket_exact_matches"] == 1


@pytest.mark.asyncio
async def test_stale_vector_is_dropped_and_counted(tmp_path):
    idx, ids = _archive(tmp_path)
    vecs = _vectors(len(ids))
    sdir = tmp_path / "semantic"
    _write_index(sdir, idx, ids, vecs, text_len_override={"yargitay:t2": 999999})  # arşivde metin değişmiş gibi
    soru = "kiracı"
    enc = FakeEncoder({soru: _near(vecs[ids.index("yargitay:t2")])})
    app = _app(tmp_path, idx, sem.SemanticIndex(sdir), enc)
    async with Client(app) as client:
        out = (await client.call_tool("arsiv_ara", {"soru": soru, "limit": 5})).data
    assert all(r["id"] != "yargitay:t2" for r in out["results"])
    assert out["semantic"]["stale_skipped"] == 1


@pytest.mark.asyncio
async def test_not_ready_falls_back_honestly(tmp_path):
    idx, ids = _archive(tmp_path)
    app = _app(tmp_path, idx, sem.SemanticIndex(tmp_path / "yok"), FakeEncoder({}))
    async with Client(app) as client:
        words = (await client.call_tool("arsiv_ara", {"kelimeler": ["kira"], "soru": "kira", "limit": 5})).data
        assert words["semantic"]["ready"] is False and words["results"]  # kelime araması yine çalışır, uyarılır
        only = (await client.call_tool("arsiv_ara", {"soru": "kira"})).data
        assert only["error"] == "semantic_not_ready" and only["results"] == []
        explicit = (await client.call_tool("arsiv_ara", {"soru": "kira", "yontem": "anlamsal"})).data
        assert explicit["error"] == "semantic_not_ready"


@pytest.mark.asyncio
async def test_fts_failure_keeps_semantic_results_as_partial(world, monkeypatch):
    idx, ids, vecs, sdir, tmp = world
    soru = "imar planı"
    enc = FakeEncoder({soru: _near(vecs[ids.index("danistay:d1")])})
    app = _app(tmp, idx, sem.SemanticIndex(sdir), enc)
    real = idx.search

    def boom(query, **args):
        if query:
            raise sqlite3.OperationalError("disk I/O")
        return real(query, **args)

    monkeypatch.setattr(idx, "search", boom)
    async with Client(app) as client:
        out = (await client.call_tool("arsiv_ara", {"kelimeler": ["imar"], "soru": soru, "limit": 3})).data
    assert out["partial"] is True and out["results"][0]["id"] == "danistay:d1"
    assert "OperationalError" in out["warnings"][0]


@pytest.mark.asyncio
async def test_status_reports_semantic_and_tool_count_is_unchanged(world):
    idx, ids, vecs, sdir, tmp = world
    app = _app(tmp, idx, sem.SemanticIndex(sdir), FakeEncoder({}))
    async with Client(app) as client:
        status = (await client.call_tool("kaynak_durumu", {})).data
        assert status["semantic"]["ready"] is True and status["semantic"]["indexed"] == len(ids)
        assert status["archive"]["semantic"]["ready"] is True
        names = {t.name for t in await client.list_tools()}
        assert "arsiv_ara" in names



# ---------- manage.py semantic-install ----------
def _stage(tmp_path, idx, ids, vecs):
    data = tmp_path / "var"
    _write_index(data / "semantic-incoming", idx, ids, vecs, split=[4, len(ids)])
    return data


def test_semantic_install_moves_segments_and_writes_manifest_last(tmp_path, monkeypatch):
    idx, ids = _archive(tmp_path)
    data = _stage(tmp_path, idx, ids, _vectors(len(ids)))
    monkeypatch.setattr(manage, "data_dir", lambda: data)
    monkeypatch.setattr(manage, "_chown_tree", lambda *a, **k: None)
    manage.semantic_install()
    live = sem.SemanticIndex(data / "semantic")
    assert live.status()["ready"] and live.status()["indexed"] == len(ids)
    assert not (data / "semantic-incoming" / "manifest.json").exists()


def test_semantic_install_rejects_corrupt_upload_and_keeps_live_untouched(tmp_path, monkeypatch):
    idx, ids = _archive(tmp_path)
    data = _stage(tmp_path, idx, ids, _vectors(len(ids)))
    monkeypatch.setattr(manage, "data_dir", lambda: data)
    monkeypatch.setattr(manage, "_chown_tree", lambda *a, **k: None)
    vec = data / "semantic-incoming" / "segments" / "seg0" / "tail.npy"
    raw = bytearray(vec.read_bytes())
    raw[-1] ^= 0xFF
    vec.write_bytes(bytes(raw))
    with pytest.raises(RuntimeError, match="Checksum mismatch"):
        manage.semantic_install()
    assert not (data / "semantic" / "manifest.json").exists()  # canlı dizin değişmedi


# ---------- kontrolcü bulguları ----------
@pytest.mark.asyncio
async def test_unexpected_semantic_failure_never_drops_keyword_results(world):
    idx, ids, vecs, sdir, tmp = world

    class Broken:
        prefix = ""

        def encode(self, text):
            raise RuntimeError("onnx patladi")

    app = _app(tmp, idx, sem.SemanticIndex(sdir), Broken())
    async with Client(app) as client:
        karma = (await client.call_tool("arsiv_ara", {"kelimeler": ["kira"], "soru": "kira tahliye", "limit": 5})).data
        assert karma["partial"] is True and {r["id"] for r in karma["results"]} >= {"yargitay:t1", "yargitay:t5"}
        assert "semantic_failed:RuntimeError" in karma["warnings"][0]
        only = (await client.call_tool("arsiv_ara", {"soru": "kira tahliye"})).data
        assert only["error"] == "semantic_failed:RuntimeError" and only["partial"] is True and only["results"] == []


@pytest.mark.asyncio
async def test_encoder_model_mismatch_closes_semantic_instead_of_ranking_wrong(tmp_path):
    import base64
    idx, ids = _archive(tmp_path)
    vecs = _vectors(len(ids))
    good = vecs[0]
    probe = [{"text": "deneme", "vec": base64.b64encode(good.tobytes()).decode()}]
    sdir = tmp_path / "semantic"
    _write_index(sdir, idx, ids, vecs, probe=probe)
    other = vecs[1]  # kosinüs ≈ 0: sunucu kodlayıcı dizüstü modelinden farklı
    enc = FakeEncoder({"deneme": other, "kira": other})
    app = _app(tmp_path, idx, sem.SemanticIndex(sdir), enc)
    async with Client(app) as client:
        out = (await client.call_tool("arsiv_ara", {"soru": "kira"})).data
    assert out["error"] == "semantic_model_mismatch" and out["results"] == []
    ok = FakeEncoder({"deneme": good, "kira": _near(vecs[ids.index("yargitay:t1")])})
    app = _app(tmp_path, idx, sem.SemanticIndex(sdir), ok)
    async with Client(app) as client:
        out = (await client.call_tool("arsiv_ara", {"soru": "kira", "limit": 3})).data
    assert out["results"][0]["id"] == "yargitay:t1"


def test_unknown_source_code_does_not_crash_and_helper_array_mismatch_closes(tmp_path):
    idx, ids = _archive(tmp_path)
    vecs = _vectors(len(ids))
    _write_index(tmp_path / "a", idx, ids, vecs, source_override={"yargitay:t1": 255})
    hits = sem.SemanticIndex(tmp_path / "a").search(_near(vecs[ids.index("yargitay:t1")]), top=3)
    assert hits[0]["id"] == "yargitay:t1" and hits[0]["source"] == "?"
    _write_index(tmp_path / "b", idx, ids, vecs, short_aux=True)  # date.npy bir satır eksik
    index = sem.SemanticIndex(tmp_path / "b")
    assert index.status()["ready"] is False and "semantic_segment_mismatch" in index.status()["error"]


def test_search_timeout_raises_instead_of_returning_partial(world):
    idx, ids, vecs, sdir, _ = world
    with pytest.raises(sem.SemanticError, match="semantic_timeout"):
        sem.SemanticIndex(sdir).search(_near(vecs[0]), timeout=-1)


@pytest.mark.asyncio
async def test_semantic_only_mode_reports_partial_coverage_at_top_level(world):
    idx, ids, vecs, sdir, tmp = world
    soru = "kira"
    enc = FakeEncoder({soru: _near(vecs[ids.index("yargitay:t1")])})
    app = _app(tmp, idx, sem.SemanticIndex(sdir), enc)
    async with Client(app) as client:
        out = (await client.call_tool("arsiv_ara", {"soru": soru, "limit": 3})).data
    assert out["partial"] is True and "2026-01-01" in out["warnings"][0] and out["result_cap"] == 50
    assert out["semantic"]["snapshot_at"] == "2026-10-21" and "anlık görüntüsüdür" in out["semantic"]["coverage_note"]


def test_semantic_install_checksums_cover_every_array(tmp_path, monkeypatch):
    idx, ids = _archive(tmp_path)
    data = _stage(tmp_path, idx, ids, _vectors(len(ids)))
    monkeypatch.setattr(manage, "data_dir", lambda: data)
    monkeypatch.setattr(manage, "_chown_tree", lambda *a, **k: None)
    date = data / "semantic-incoming" / "segments" / "seg1" / "date.npy"
    raw = bytearray(date.read_bytes())
    raw[-1] ^= 0xFF
    date.write_bytes(bytes(raw))
    with pytest.raises(RuntimeError, match="Checksum mismatch: seg1/date"):
        manage.semantic_install()
    assert not (data / "semantic" / "manifest.json").exists()


# ---------- karma birleştirme, kelime geri çekilmesi, aynı künye (25.10.2026) ----------
def test_karma_merge_puts_agreement_first_then_two_semantic_per_keyword():
    from hukuki_mcp.tools_v2 import _karma_merge

    kw = [{"id": i} for i in ("k1", "ortak", "k2", "k3")]
    sm = [{"id": i} for i in ("s1", "s2", "ortak", "s3", "s4")]
    out = _karma_merge(kw, sm)
    assert [r["id"] for r in out] == ["ortak", "s1", "s2", "k1", "s3", "s4", "k2", "k3"]
    assert out[0]["eslesme"] == ["kelime", "anlamsal"] and out[3]["eslesme"] == ["kelime"]
    assert [r["id"] for r in _karma_merge([], sm)] == ["s1", "s2", "ortak", "s3", "s4"]  # kelime boşsa anlamsal sıra


def test_same_docket_published_twice_is_shown_once_with_the_other_id():
    from hukuki_mcp.tools_v2 import _collapse_same_docket

    base = {"source": "yargitay", "court": "9. Hukuk Dairesi", "esas_no": "2025/1", "karar_no": "2025/2",
            "karar_tarihi": "2025-03-01"}
    rows = [{**base, "id": "a"}, {"id": "x", **{**base, "karar_no": "2025/3"}}, {**base, "id": "b"},
            {**base, "id": "c", "karar_no": ""}, {**base, "id": "d", "karar_no": ""}]
    rows += [{**base, "id": "e", "karar_no": "-"}, {**base, "id": "f", "karar_no": "-"}]
    rows[0]["eslesme"], rows[2]["eslesme"] = ["kelime"], ["anlamsal"]
    out = _collapse_same_docket(rows)
    assert [r["id"] for r in out] == ["a", "x", "c", "d", "e", "f"]  # eksik/yer tutucu künyeler birleştirilmez
    assert out[0]["ayni_kunye_ids"] == ["b"] and "ayni_kunye_ids" not in rows[0]
    assert out[0]["eslesme"] == ["kelime", "anlamsal"]  # iki kimlik iki yöntemden: ikisi de görünür


@pytest.mark.asyncio
async def test_zero_keyword_hits_drop_absent_words_first_and_say_so(world):
    idx, ids, vecs, sdir, tmp = world
    app = _app(tmp, idx, sem.SemanticIndex(sdir), FakeEncoder({}))
    async with Client(app) as client:
        out = (await client.call_tool("arsiv_ara", {"kelimeler": ["kira", "davası", "zzbulunmaz"], "limit": 5})).data
        assert {r["id"] for r in out["results"]} == {"yargitay:t1", "yargitay:t5"}
        assert out["relaxed"] is True and out["dropped_terms"] == ["zzbulunmaz"]
        assert "zzbulunmaz" in out["warnings"][0] and out["query_attempts"][0]["results"] == 0
        strict = (await client.call_tool("arsiv_ara", {"kelimeler": ["kira", "tahliye", "davası"], "limit": 5})).data
        assert "relaxed" not in strict and [r["id"] for r in strict["results"]] == ["yargitay:t1"]
        # İki kelime tek kelimeye indirilmez; büyük/küçük harf farklı yinelenen kelime ayrı sayılmaz.
        for words in (["kira", "zzbulunmaz"], ["Kira", "kira", "zzbulunmaz"]):
            two = (await client.call_tool("arsiv_ara", {"kelimeler": words, "limit": 5})).data
            assert two["results"] == [] and "query_attempts" not in two
        # Geriye 2 kelime kalmıyorsa deneme yapılmaz; not yine "kanıtlamaz" der.
        none = (await client.call_tool("arsiv_ara", {"kelimeler": ["zzyok1", "zzyok2", "kira"], "limit": 5})).data
        assert none["results"] == [] and len(none["query_attempts"]) == 1 and "kanıtlamaz" in none["note"]


@pytest.mark.asyncio
async def test_relaxation_drops_most_common_word_first_when_all_words_exist(world):
    idx, ids, vecs, sdir, tmp = world
    app = _app(tmp, idx, sem.SemanticIndex(sdir), FakeEncoder({}))
    async with Client(app) as client:
        out = (await client.call_tool("arsiv_ara", {"kelimeler": ["kira", "tahliye", "imar"], "limit": 5})).data
    assert [a.get("cikarilan") for a in out["query_attempts"]] == [None, ["kira"], ["tahliye"], ["imar"]]
    assert out["dropped_terms"] == ["imar"] and [r["id"] for r in out["results"]] == ["yargitay:t1"]


@pytest.mark.asyncio
async def test_relaxed_results_page_consistently(world):
    idx, ids, vecs, sdir, tmp = world
    app = _app(tmp, idx, sem.SemanticIndex(sdir), FakeEncoder({}))
    words = ["kira", "davası", "zzbulunmaz"]
    async with Client(app) as client:
        pages = [(await client.call_tool("arsiv_ara", {"kelimeler": words, "limit": 1, "page": n})).data
                 for n in (1, 2, 3)]
    assert pages[0]["has_more"] is True and pages[1]["relaxed"] is True
    assert {pages[0]["results"][0]["id"], pages[1]["results"][0]["id"]} == {"yargitay:t1", "yargitay:t5"}
    assert pages[2]["results"] == [] and pages[2]["relaxed"] is True  # sonuçlar bitti; başka seçime geçilmez
    assert "önceki sayfalarda bitti" in pages[2]["note"]


@pytest.mark.asyncio
async def test_suffix_tolerance_adds_inflected_forms_when_exact_is_empty(world):
    idx, ids, vecs, sdir, tmp = world
    app = _app(tmp, idx, sem.SemanticIndex(sdir), FakeEncoder({}))
    async with Client(app) as client:
        out = (await client.call_tool("arsiv_ara", {"kelimeler": ["kiracı"], "limit": 5})).data
        assert [r["id"] for r in out["results"]] == ["yargitay:t2"]  # "kiracının"
        assert out["results"][0]["ek_toleransi"] is True and out["ek_toleransi_kelimeler"] == {"kiracı": "kirac*"}
        assert "ek farkları" in out["warnings"][0] and "kiracı" in out["warnings"][0]
        # Birebir sonuç yeterliyse (limit kadar) tolerans hiç devreye girmez; çıktı eskisiyle aynı.
        full = (await client.call_tool("arsiv_ara", {"kelimeler": ["davası"], "limit": 2})).data
        assert len(full["results"]) == 2 and "ek_toleransi_kelimeler" not in full and "warnings" not in full
        # Yalnız 1. sayfa: sayfa 2'de tolerans sonucu karışmaz.
        page2 = (await client.call_tool("arsiv_ara", {"kelimeler": ["kiracı"], "limit": 5, "page": 2})).data
        assert page2["results"] == [] and "ek_toleransi_kelimeler" not in page2


@pytest.mark.asyncio
async def test_suffix_tolerance_keeps_exact_results_first_and_unflagged(world, monkeypatch):
    idx, ids, vecs, sdir, tmp = world
    real = idx.search

    def spy(query="", **kw):
        if kw.get("fts_override"):  # toleranslı çağrı: t1 (birebirde de var) + t5 (yeni) döndür
            kw["fts_override"] = '"kira"'
        return real(query, **kw)

    monkeypatch.setattr(idx, "search", spy)
    app = _app(tmp, idx, sem.SemanticIndex(sdir), FakeEncoder({}))
    async with Client(app) as client:
        out = (await client.call_tool("arsiv_ara", {"kelimeler": ["tahliye"], "limit": 5})).data
    rows = out["results"]
    assert rows[0]["id"] == "yargitay:t1" and "ek_toleransi" not in rows[0]  # birebir önde, işaretsiz
    assert [r["id"] for r in rows].count("yargitay:t1") == 1  # tekrar yok
    assert [r["id"] for r in rows[1:]] == ["yargitay:t5"]
    assert all(r["ek_toleransi"] is True for r in rows[1:])


@pytest.mark.asyncio
async def test_suffix_tolerance_failure_is_reported_not_silent(world, monkeypatch):
    idx, ids, vecs, sdir, tmp = world
    real = idx.search

    def spy(query="", **kw):
        if kw.get("fts_override"):
            return {"results": [], "error": "query_timeout", "searched": True}
        return real(query, **kw)

    monkeypatch.setattr(idx, "search", spy)
    app = _app(tmp, idx, sem.SemanticIndex(sdir), FakeEncoder({}))
    async with Client(app) as client:
        out = (await client.call_tool("arsiv_ara", {"kelimeler": ["tahliye"], "limit": 5})).data
    assert [r["id"] for r in out["results"]] == ["yargitay:t1"]  # birebir sonuç korunur
    assert out["partial"] is True and "tamamlanamadı" in out["warnings"][0]


@pytest.mark.asyncio
async def test_relaxation_reports_timeouts_instead_of_silence(world, monkeypatch):
    idx, ids, vecs, sdir, tmp = world
    real = idx.search

    def slow(query="", **kw):
        assert kw.get("deadline") is None or kw["deadline"] > 0  # gevşetme bütçesi arşiv sorgusuna iner
        if "zzbulunmaz" not in query and query:
            return {"results": [], "error": "query_timeout", "searched": True}
        return real(query, **kw)

    monkeypatch.setattr(idx, "search", slow)
    app = _app(tmp, idx, sem.SemanticIndex(sdir), FakeEncoder({}))
    async with Client(app) as client:
        out = (await client.call_tool("arsiv_ara", {"kelimeler": ["kira", "davası", "zzbulunmaz"], "limit": 5})).data
    assert out["results"] == [] and out["partial"] is True
    assert "kesin değildir" in out["warnings"][0] and out["query_attempts"][1]["error"] == "query_timeout"


@pytest.mark.asyncio
async def test_twice_published_decision_is_one_row_and_exact_count_matches(tmp_path):
    root = tmp_path / "input" / "yargitay"
    root.mkdir(parents=True)
    base = {"source": "yargitay", "court": "9. Hukuk Dairesi", "esas_no": "2026/90", "karar_no": "2026/91",
            "karar_tarihi": "2026-03-01", "mevzuat_atif": []}
    rows = [{**base, "id": "yargitay:a", "document_id": "a", "text": "kıdem tazminatı kararı"},
            {**base, "id": "yargitay:b", "document_id": "b", "text": "kıdem tazminatı kararı."},
            {**base, "id": "yargitay:c", "document_id": "c", "karar_no": "2026/92", "text": "kıdem tazminatı başka"}]
    pq.write_table(pa.Table.from_pylist(rows), root / "train.parquet")
    idx = ArchiveIndex(tmp_path / "idx.sqlite")
    idx.build(root.parent, progress=lambda _: None)
    app = _app(tmp_path, idx, sem.SemanticIndex(tmp_path / "yok"), FakeEncoder({}))
    async with Client(app) as client:
        out = (await client.call_tool("arsiv_ara", {"kelimeler": ["2026/90"], "limit": 5})).data
    assert [r["id"] for r in out["results"]] == ["yargitay:a", "yargitay:c"]
    assert out["results"][0]["ayni_kunye_ids"] == ["yargitay:b"] and out["docket_exact_matches"] == 2


@pytest.mark.asyncio
async def test_hybrid_reports_keyword_relaxation(world):
    idx, ids, vecs, sdir, tmp = world
    soru = "kiracı kirayı ödemedi evi boşaltma"
    enc = FakeEncoder({soru: _near(vecs[ids.index("yargitay:t2")])})
    app = _app(tmp, idx, sem.SemanticIndex(sdir), enc)
    async with Client(app) as client:
        out = (await client.call_tool("arsiv_ara", {"kelimeler": ["kira", "davası", "zzbulunmaz"], "soru": soru,
                                                    "limit": 5})).data
    assert out["relaxed"] is True and out["dropped_terms"] == ["zzbulunmaz"]
    assert out["partial"] is True and any("zzbulunmaz" in w for w in out["warnings"])
    order = [r["id"] for r in out["results"]]
    # İki yöntemin ortak bulduğu (kira geçen) kararlar önce, ardından anlamsalın ilk sonucu t2
    assert set(order[:2]) == {"yargitay:t1", "yargitay:t5"} and order[2] == "yargitay:t2"
    assert out["results"][0]["eslesme"] == ["kelime", "anlamsal"]


@pytest.mark.asyncio
async def test_failed_narrower_attempt_marks_later_relaxed_results_partial(world, monkeypatch):
    idx, ids, vecs, sdir, tmp = world
    real = idx.search
    seen = []

    def flaky(query="", **kw):
        seen.append(kw.get("deadline"))
        if query == '"tahliye" AND "imar"':  # ilk deneme ('kira' çıkarılmış) zaman aşımı
            return {"results": [], "error": "query_timeout", "searched": True}
        return real(query, **kw)

    monkeypatch.setattr(idx, "search", flaky)
    app = _app(tmp, idx, sem.SemanticIndex(sdir), FakeEncoder({}))
    async with Client(app) as client:
        out = (await client.call_tool("arsiv_ara", {"kelimeler": ["kira", "tahliye", "imar"], "limit": 5})).data
    assert out["dropped_terms"] == ["imar"] and out["partial"] is True
    assert any("kesin değildir" in w for w in out["warnings"])
    assert all(d is not None for d in seen[1:])  # gevşetme denemeleri bütçeyle sınırlı


def test_collapse_twice_does_not_repeat_ids_or_touch_inputs():
    from hukuki_mcp.tools_v2 import _collapse_same_docket

    base = {"source": "yargitay", "court": "9. Hukuk Dairesi", "esas_no": "2025/1", "karar_no": "2025/2",
            "karar_tarihi": "2025-03-01"}
    kw_side = _collapse_same_docket([{**base, "id": "A", "eslesme": ["kelime"]}, {**base, "id": "B"}])
    snapshot = list(kw_side[0]["ayni_kunye_ids"])
    out = _collapse_same_docket([*kw_side, {**base, "id": "B", "eslesme": ["anlamsal"]}])
    assert [r["id"] for r in out] == ["A"] and out[0]["ayni_kunye_ids"] == ["B"]
    assert kw_side[0]["ayni_kunye_ids"] == snapshot  # girdi listesi değişmez


def test_karma_merge_moves_semantic_hits_without_any_keyword_to_the_back_and_flags_them():
    from hukuki_mcp.tools_v2 import _karma_merge

    sm = [{"id": "alakasiz", "kelime_destegi": 0}, {"id": "s2", "kelime_destegi": 2}, {"id": "s3", "kelime_destegi": 1}]
    out = _karma_merge([{"id": "k1"}], sm)
    assert [r["id"] for r in out] == ["s2", "s3", "k1", "alakasiz"]
    assert out[-1]["kelime_yok"] is True and "kelime_yok" not in out[0]
    assert [r["id"] for r in _karma_merge([], [{"id": "a"}, {"id": "b"}])] == ["a", "b"]  # destek ölçülmediyse sıra aynen


def test_term_support_counts_terms_with_suffixes_and_multiword_terms():
    from hukuki_mcp.query import term_support

    text = "Kiracı, kiraya veren ile yapılan sözleşme gereği TAHLİYESİNE ve fazla çalışma ücretine karar verildi."
    assert term_support(text, ["kira", "tahliye", "fazla mesai", "çalışma ücreti"]) == 3  # "fazla mesai" yok
    assert term_support("Hırsızlık suçundan hüküm kuruldu.", ["kira", "tahliye"]) == 0
    assert term_support(text, []) == 0


def test_karma_merge_keeps_unsupported_semantic_hits_behind_all_keyword_hits():
    from hukuki_mcp.tools_v2 import _karma_merge, _collapse_same_docket

    sm = [{"id": f"y{i}", "kelime_destegi": 0} for i in range(5)] + [{"id": "d1", "kelime_destegi": 2}]
    kw = [{"id": f"k{i}"} for i in range(8)]
    out = _karma_merge(kw, sm)
    ids = [r["id"] for r in out]
    assert ids[:9] == ["d1", "k0", "k1", "k2", "k3", "k4", "k5", "k6", "k7"]  # kelime sonuçları kelimesiz anlamsalların önünde
    assert ids[9:] == [f"y{i}" for i in range(5)] and all(r.get("kelime_yok") for r in out[9:])
    base = {"source": "yargitay", "court": "9. HD", "esas_no": "2025/1", "karar_no": "2025/2", "karar_tarihi": "2025-03-01"}
    merged = _collapse_same_docket([{**base, "id": "a", "eslesme": ["anlamsal"], "kelime_yok": True},
                                    {**base, "id": "b", "eslesme": ["kelime"]}])
    assert len(merged) == 1 and "kelime_yok" not in merged[0] and merged[0]["eslesme"] == ["anlamsal", "kelime"]


@pytest.mark.asyncio
async def test_hidden_semantic_tool_points_to_arsiv_ara_instead_of_claiming_unconfigured(world):
    idx, ids, vecs, sdir, tmp = world
    app = _app(tmp, idx, sem.SemanticIndex(sdir), FakeEncoder({}))
    async with Client(app) as client:
        out = (await client.call_tool("semantik_ictihat_ara", {"query": "kira"})).data
    assert out["error"] == "semantic_tool_moved" and "arsiv_ara(soru=" in out["message"] and out["results"] == []


@pytest.mark.asyncio
async def test_suffix_tolerance_does_not_replace_word_dropping_relaxation(world, monkeypatch):
    """Birebir 0 + toleranslı sonuç var: kelime azaltma sonuçları tolerans yüzünden kaybolmamalı (08.11 ölçümü: #23)."""
    idx, ids, vecs, sdir, tmp = world
    real = idx.search

    def spy(query="", **kw):
        if kw.get("fts_override"):  # toleranslı çağrı yalnız t2'yi (ek farklı) getirsin
            kw["fts_override"] = '"kiracının"'
        return real(query, **kw)

    monkeypatch.setattr(idx, "search", spy)
    app = _app(tmp, idx, sem.SemanticIndex(sdir), FakeEncoder({}))
    async with Client(app) as client:
        out = (await client.call_tool("arsiv_ara", {"kelimeler": ["kira", "tahliye", "zzbulunmaz"], "limit": 5})).data
    got = [r["id"] for r in out["results"]]
    assert got == ["yargitay:t2", "yargitay:t1"]  # toleranslı önde, gevşetme sonucu (eskiden tek sonuç) arkada
    assert out["results"][0]["ek_toleransi"] is True and "ek_toleransi" not in out["results"][1]
    assert out["relaxed"] is True and out["dropped_terms"] == ["zzbulunmaz"]
    assert any("zzbulunmaz" in w for w in out["warnings"]) and any("ek farkları" in w for w in out["warnings"])


@pytest.mark.asyncio
async def test_tolerance_and_relaxation_warnings_are_not_duplicated(world, monkeypatch):
    """Birebir 0, tolerans sonuç veriyor, gevşetme sonuçsuz: her uyarı bir kez (kontrolcü bulgusu 1)."""
    idx, ids, vecs, sdir, tmp = world
    real = idx.search

    def spy(query="", **kw):
        if kw.get("fts_override"):
            kw["fts_override"] = '"kiracının"'
        return real(query, **kw)

    monkeypatch.setattr(idx, "search", spy)
    app = _app(tmp, idx, sem.SemanticIndex(sdir), FakeEncoder({}))
    async with Client(app) as client:
        # tüm kelimeler arşivde yok → gevşetme geride <2 kelime bırakır, sonuç vermez
        out = (await client.call_tool("arsiv_ara", {"kelimeler": ["zzyok1", "zzyok2", "tahliye"], "limit": 5})).data
    assert [r["id"] for r in out["results"]] == ["yargitay:t2"] and out["results"][0]["ek_toleransi"] is True
    warnings = out["warnings"]
    assert len(warnings) == len(set(warnings)) and sum("ek farkları" in w for w in warnings) == 1


@pytest.mark.asyncio
async def test_tolerance_failure_then_empty_relaxation_reports_once(world, monkeypatch):
    idx, ids, vecs, sdir, tmp = world
    real = idx.search

    def spy(query="", **kw):
        if kw.get("fts_override"):
            return {"results": [], "error": "query_timeout", "searched": True}
        return real(query, **kw)

    monkeypatch.setattr(idx, "search", spy)
    app = _app(tmp, idx, sem.SemanticIndex(sdir), FakeEncoder({}))
    async with Client(app) as client:
        out = (await client.call_tool("arsiv_ara", {"kelimeler": ["zzyok1", "zzyok2", "tahliye"], "limit": 5})).data
    assert out["partial"] is True
    assert sum("genişletilmiş arama tamamlanamadı" in w for w in out["warnings"]) == 1


@pytest.mark.asyncio
async def test_tolerance_survives_parenthesis_and_dash_words(world):
    """Dengesiz parantez/tek tire özet sorgusunu bozmaz; tolerans hata verip partial olmaz (bulgu 2)."""
    idx, ids, vecs, sdir, tmp = world
    app = _app(tmp, idx, sem.SemanticIndex(sdir), FakeEncoder({}))
    async with Client(app) as client:
        out = (await client.call_tool("arsiv_ara", {"kelimeler": ["kiracı", "(evi"], "limit": 5})).data
    assert not out.get("partial")
    assert all("ValueError" not in w for w in out.get("warnings", []))


@pytest.mark.asyncio
async def test_merged_rows_are_marked_and_karma_carries_flags(world, monkeypatch):
    idx, ids, vecs, sdir, tmp = world
    real = idx.search

    def spy(query="", **kw):
        if kw.get("fts_override"):
            kw["fts_override"] = '"kiracının"'
        return real(query, **kw)

    monkeypatch.setattr(idx, "search", spy)
    app = _app(tmp, idx, sem.SemanticIndex(sdir), FakeEncoder({"kiracı tahliye": vecs[ids.index("yargitay:t2")]}))
    async with Client(app) as client:
        kelime = (await client.call_tool("arsiv_ara", {"kelimeler": ["kira", "tahliye", "zzbulunmaz"], "limit": 5})).data
        assert [r.get("kelime_azaltma") for r in kelime["results"]] == [None, True]  # gevşetme satırı işaretli
        karma = (await client.call_tool("arsiv_ara", {"soru": "kiracı tahliye", "kelimeler": ["kira", "tahliye", "zzbulunmaz"],
                                                      "yontem": "karma", "limit": 5})).data
    assert "ek_toleransi_kelimeler" in karma
    t2 = next(r for r in karma["results"] if r["id"] == "yargitay:t2")
    assert t2["ek_toleransi"] is True  # anlamsal kopya da bulsa işaret kaybolmaz

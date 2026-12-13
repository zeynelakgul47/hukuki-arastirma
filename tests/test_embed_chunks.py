import importlib.util
import sys
from pathlib import Path

import numpy as np
import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "embed_chunks.py"


@pytest.fixture(scope="module")
def ec():
    sys.path.insert(0, str(SCRIPT.parent))
    spec = importlib.util.spec_from_file_location("embed_chunks", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(mod)
    except ModuleNotFoundError:
        pytest.skip("embed bağımlılıkları yok")
    return mod


@pytest.mark.parametrize("court", [
    "Hukuk Genel Kurulu", "Ceza Genel Kurulu", "Yargıtay İçtihadı Birleştirme Büyük Genel Kurulu",
    "İdari Dava Daireleri Kurulu", "Vergi Dava Daireleri Kurulu", "Ceza Daireleri Başkanlar Kurulu",
    "Danıştay İçtihatları Birleştirme Kurulu"])
def test_ust_kurul_taninir(ec, court):
    assert ec.is_board(court)


@pytest.mark.parametrize("court", ["9. Hukuk Dairesi", "Danıştay 4. Daire", "Anayasa Mahkemesi", "", None])
def test_daire_ust_kurul_degil(ec, court):
    assert not ec.is_board(court)


def test_hedef_kademe(ec, tmp_path, monkeypatch):
    monkeypatch.setattr(ec, "OUT", tmp_path)
    tier = np.array([0, 0, 1, 1, 1], np.uint8)
    (tmp_path / "chunk-hedef.json").write_text('{"tiers": ["a"]}')
    assert ec.goal(tier) == 2
    (tmp_path / "chunk-hedef.json").write_text('{"tiers": ["a", "b"]}')
    assert ec.goal(tier) == 5

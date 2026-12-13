"""Ek 6: haftalık kalite nöbetçisi (hukuki_mcp/kalite.py)."""

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from hukuki_mcp import kalite
from hukuki_mcp.kalite import Kalite, report, summary_for_nobetci, write_report

SORULAR = {"surum_taban": "t", "sorular": [
    {"ad": "kelime-01", "tur": "kelime", "hedef": "yargitay:1", "taban": 2, "kelimeler": ["a", "b"]},
    {"ad": "anlamsal-01", "tur": "anlamsal", "hedef": "yargitay:2", "taban": 1, "soru": "soru metni"},
    {"ad": "karma-01", "tur": "karma", "hedef": "yargitay:3", "taban": 4, "kelimeler": ["a"], "soru": "s"},
    {"ad": "kunye-01", "tur": "kunye", "hedef": "yargitay:4", "esas_no": "2020/1", "karar_no": "2021/2"},
    {"ad": "mevzuat-01", "tur": "mevzuat", "hedef": "6098", "phrase": "Türk Borçlar Kanunu"},
]}


class Client:
    def __init__(self, ranks):
        self.ranks = ranks
        self.calls = []

    async def call_tool(self, tool, args):
        self.calls.append((tool, args))
        if tool == "arsiv_ara":
            ids = self.ranks[args["yontem"]]
            body = {"results": [{"id": i} for i in ids]}
        elif tool == "ictihat_ara":
            body = {"results": [{"id": "yargitay:4"}], "kunye_durumu": {"durum": "eslesti", "ids": ["yargitay:4"]}}
        else:
            body = {"documents": [{"mevzuat_no": 6098}]}
        return SimpleNamespace(content=[SimpleNamespace(text=json.dumps(body))])


@pytest.mark.asyncio
async def test_iyi_durumda_ok_ve_arama_argumanlari():
    client = Client({"kelime": ["x", "yargitay:1"], "anlamsal": ["yargitay:2"], "karma": ["a", "b", "c", "yargitay:3"]})
    value = await Kalite(client, "/tmp", SORULAR).run()
    assert value["seviye"] == "ok" and value["ok"] and not value["dusenler"]
    by = {r["ad"]: r for r in value["sorular"]}
    assert by["kelime-01"]["sira"] == 2 and by["karma-01"]["sira"] == 4
    args = {c[1]["yontem"]: c[1] for c in client.calls if c[0] == "arsiv_ara"}
    assert "soru" not in args["kelime"] and "kelimeler" not in args["anlamsal"]
    assert args["karma"]["kelimeler"] == ["a"] and args["karma"]["soru"] == "s"
    assert value["ilk10"]["kelime"] == {"soru": 1, "ilk10": 1}


@pytest.mark.asyncio
async def test_dusen_soru_uyari_ve_kaybolan():
    client = Client({"kelime": ["x"] * 12 + ["yargitay:1"], "anlamsal": [], "karma": ["yargitay:3"]})
    value = await Kalite(client, "/tmp", SORULAR).run()
    assert value["seviye"] == "uyari" and set(value["dusenler"]) == {"kelime-01", "anlamsal-01"}  # 13. sıra ve kayıp
    assert not value["bozuklar"]


def test_kunye_mevzuat_bozulursa_hata_ve_esik():
    ok = {"ad": "m", "tur": "mevzuat", "hedef": "6098", "tamam": False}
    assert Kalite._durum(ok) == "bozuk"
    rows = [{**ok, "durum": "bozuk"}]
    assert report(rows)["seviye"] == "hata"
    dusen = [{"ad": f"k{i}", "tur": "kelime", "hedef": "x", "taban": 1, "sira": None, "durum": "dustu"} for i in range(kalite.HATA_ESIGI)]
    assert report(dusen)["seviye"] == "hata"
    assert report(dusen[:-1])["seviye"] == "uyari"


def test_nobetci_ozeti(tmp_path):
    assert summary_for_nobetci(tmp_path)[0] == "ok"  # henüz koşmadı: alarm yok
    value = report([{"ad": "k", "tur": "kelime", "hedef": "x", "taban": 1, "sira": 3, "durum": "ok"}])
    write_report(tmp_path, value)
    assert summary_for_nobetci(tmp_path)[0] == "ok"
    assert (tmp_path / kalite.HISTORY_NAME).read_text(encoding="utf-8").count("\n") == 1
    old = datetime.now(UTC) + timedelta(days=kalite.STALE_DAYS + 1)
    assert summary_for_nobetci(tmp_path, now=old)[0] == "uyari"
    bad = report([{"ad": "k", "tur": "kelime", "hedef": "x", "taban": 1, "sira": None, "durum": "dustu"}])
    write_report(tmp_path, bad)
    seviye, ayrinti = summary_for_nobetci(tmp_path)
    assert seviye == "uyari" and "k" in ayrinti

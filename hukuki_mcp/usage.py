"""Which tools are really used? One small row per tool call, never the query.

Stored apart from the archive in `tool-usage.sqlite`. Query text and decision
content are not recorded (queries can carry client information); only the tool
name, a few fixed-vocabulary parameters, outcome, result count and timing.
A logging failure never changes what the tool returns, and a tool never waits
for its own log line: writes go to a private single-thread executor.
"""

from __future__ import annotations

import json
import re
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from fastmcp.server.middleware import Middleware

RETENTION_DAYS = 365
_PRUNE_EVERY = 500
# Only machine-style error codes are stored; anything free-form becomes "other".
_ERROR_CODE = re.compile(r"^[a-z_]{1,40}$")
_SCHEMA = """
CREATE TABLE IF NOT EXISTS calls(
 ts TEXT NOT NULL, tool TEXT NOT NULL, kurum TEXT NOT NULL DEFAULT '',
 kaynak TEXT NOT NULL DEFAULT '', court TEXT NOT NULL DEFAULT '',
 client TEXT NOT NULL DEFAULT '', outcome TEXT NOT NULL, results INTEGER,
 ms INTEGER NOT NULL, query_len INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS calls_ts ON calls(ts);
"""


def _short(value: Any, limit: int = 60) -> str:
    if isinstance(value, (list, tuple)):
        value = ",".join(str(v) for v in value)
    return str(value or "")[:limit]


def _institution_label(value: Any) -> str:
    """Yalnız bilinen kurum adları kaydedilir; serbest metin (sorgu sızıntısı) "diger" olur."""
    if value in (None, ""):
        return ""
    from .tools_v2 import INSTITUTIONS  # geç içe aktarma: usage modülü hafif kalır

    return value if isinstance(value, str) and value in INSTITUTIONS else "diger"


def _arsiv_method(arguments: dict[str, Any]) -> str:
    """arsiv_ara'nın istenen yöntemi: yontem verilmişse o; otomatikte soru+kelime → karma, yalnız soru → anlamsal."""
    method = arguments.get("yontem") or "otomatik"
    if method != "otomatik":
        return method if method in ("kelime", "anlamsal", "karma") else "diger"
    soru = str(arguments.get("soru") or "").strip()
    if not soru:
        return "kelime"
    return "karma" if arguments.get("kelimeler") else "anlamsal"


def _describe(arguments: dict[str, Any] | None) -> dict[str, Any]:
    arguments = arguments or {}
    query = arguments.get("query") or arguments.get("q") or arguments.get("arama") or ""
    return {
        "kurum": _institution_label(arguments.get("kurum")),
        "kaynak": _short(arguments.get("kaynak") or arguments.get("source") or arguments.get("sources")),
        "court": _short(arguments.get("court") or arguments.get("daire")),
        "query_len": len(query) if isinstance(query, str) else 0,
    }


def _classify(result: Any) -> tuple[str, int | None]:
    """(outcome, result count) from the single JSON text copy; parsed once."""
    try:
        payload = json.loads(result.content[0].text)
    except Exception:  # noqa: BLE001 - not JSON or no content
        return "ok", None
    if not isinstance(payload, dict):
        return "ok", None
    results = payload.get("results")
    count = len(results) if isinstance(results, list) else None
    if count is None and isinstance(payload.get("sorular"), list):  # hmgs_calis soru
        count = len(payload["sorular"])
    elif count is None and type(payload.get("eslesen")) is int:  # hmgs_calis konu
        count = payload["eslesen"]
    error = payload.get("error")
    if error == "source_disabled":
        return "source_disabled", count
    if error:
        code = error if isinstance(error, str) and _ERROR_CODE.match(error) else "other"
        return "error:" + code, count
    return "ok", count


class UsageStore:
    """Writes go through one worker thread that owns the only connection."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self._writes = 0
        self._local = threading.local()
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="mve-usage")
        with closing(sqlite3.connect(self.path, timeout=5)) as con:
            con.execute("PRAGMA journal_mode=WAL")
            con.executescript(_SCHEMA)
            self._prune(con)

    def _connection(self) -> sqlite3.Connection:
        con = getattr(self._local, "con", None)
        if con is None:
            con = sqlite3.connect(self.path, timeout=5)
            con.execute("PRAGMA synchronous=NORMAL")
            self._local.con = con
        return con

    @staticmethod
    def _prune(con: sqlite3.Connection) -> None:
        cutoff = (datetime.now(UTC) - timedelta(days=RETENTION_DAYS)).isoformat()
        con.execute("DELETE FROM calls WHERE ts < ?", (cutoff,))
        con.commit()

    def submit(self, **row: Any) -> None:
        """Queue a row; never blocks and never raises."""
        try:
            self._pool.submit(self._write, row)
        except Exception:  # noqa: BLE001 - e.g. executor already shut down
            pass

    def flush(self) -> None:
        """Wait until everything queued so far is written (tests, shutdown)."""
        self._pool.submit(lambda: None).result(timeout=10)

    def _write(self, row: dict[str, Any]) -> None:
        try:
            self.record(**row)
        except Exception:  # noqa: BLE001 - metrics must never raise
            pass

    def record(self, *, tool: str, client: str, outcome: str, results: int | None, ms: int,
               arguments: dict[str, Any] | None) -> None:
        # HMGS çalışma aracı: yalnız araç/kurum etiketi; arama, soru kimliği, şık, ders vb. hiç okunmaz.
        fields = (
            {"kurum": "hmgs", "kaynak": "", "court": "", "query_len": 0}
            if tool == "hmgs_calis" else _describe(arguments)
        )
        if tool == "arsiv_ara":  # anlamsal deneme dönemi ölçümü: yalnız istenen yöntem etiketi (metin yazılmaz)
            tool = f"arsiv_ara[{_arsiv_method(arguments or {})}]"
        con = self._connection()
        con.execute(
            "INSERT INTO calls(ts,tool,kurum,kaynak,court,client,outcome,results,ms,query_len)"
            " VALUES(?,?,?,?,?,?,?,?,?,?)",
            (datetime.now(UTC).isoformat(timespec="seconds"), tool[:80], fields["kurum"],
             fields["kaynak"], fields["court"], client[:60], outcome, results, ms,
             fields["query_len"]),
        )
        con.commit()
        self._writes += 1
        if self._writes % _PRUNE_EVERY == 0:
            self._prune(con)


def summary(path: Path, days: int = 30) -> dict[str, Any]:
    """Read-only roll-up for `manage.py usage` (days are Istanbul calendar days)."""
    cutoff = (datetime.now(UTC) - timedelta(days=days)).isoformat()
    uri = Path(path).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as con:
        def rows(sql: str) -> list[dict[str, Any]]:
            cur = con.execute(sql, (cutoff,))
            names = [c[0] for c in cur.description]
            return [dict(zip(names, r)) for r in cur.fetchall()]

        per_tool = rows(
            "SELECT tool, count(*) calls,"
            " sum(outcome LIKE 'error%') errors,"
            " sum(outcome='source_disabled') disabled,"
            " sum(results=0) zero_results,"
            " sum(results IS NOT NULL) with_count,"
            " cast(avg(ms) AS INTEGER) avg_ms, max(ms) max_ms"
            " FROM calls WHERE ts >= ? GROUP BY tool ORDER BY calls DESC"
        )
        per_kurum = rows(
            "SELECT kurum, count(*) calls, sum(outcome='source_disabled') disabled,"
            " sum(outcome LIKE 'error%') errors, sum(results=0) zero_results"
            " FROM calls WHERE ts >= ? AND kurum != '' GROUP BY kurum ORDER BY calls DESC"
        )
        per_client = rows(
            "SELECT client, count(*) calls FROM calls WHERE ts >= ?"
            " GROUP BY client ORDER BY calls DESC"
        )
        per_day = rows(
            "SELECT substr(datetime(ts,'+3 hours'),1,10) day, count(*) calls FROM calls"
            " WHERE ts >= ? GROUP BY day ORDER BY day"
        )
    return {"days": days, "per_tool": per_tool, "per_kurum": per_kurum,
            "per_client": per_client, "per_day": per_day}


def format_summary(data: dict[str, Any]) -> str:
    lines = [f"Son {data['days']} gün araç kullanımı"]
    total = sum(r["calls"] for r in data["per_tool"])
    lines.append(f"Toplam çağrı: {total}")
    lines.append("")
    lines.append(f"{'araç':28}{'çağrı':>7}{'hata':>6}{'kapalı':>8}{'0 sonuç':>9}{'ort ms':>8}{'max ms':>8}")
    for r in data["per_tool"]:
        lines.append(
            f"{r['tool'][:27]:28}{r['calls']:>7}{r['errors'] or 0:>6}{r['disabled'] or 0:>8}"
            f"{r['zero_results'] or 0:>9}{r['avg_ms']:>8}{r['max_ms']:>8}"
        )
    if data["per_kurum"]:
        lines += ["", f"{'kurum':20}{'çağrı':>7}{'hata':>6}{'kapalı':>8}{'0 sonuç':>9}"]
        for r in data["per_kurum"]:
            lines.append(
                f"{r['kurum'][:19]:20}{r['calls']:>7}{r['errors'] or 0:>6}"
                f"{r['disabled'] or 0:>8}{r['zero_results'] or 0:>9}"
            )
    if data["per_client"]:
        lines += ["", "Bağlayıcı: " + ", ".join(
            f"{r['client'] or '(bilinmiyor)'}={r['calls']}" for r in data["per_client"])]
    if data["per_day"]:
        lines += ["", "Günlük: " + ", ".join(f"{r['day'][5:]}={r['calls']}" for r in data["per_day"])]
    return "\n".join(lines)


def _ua_label(user_agent: str) -> str:
    """Coarse connector label from an HTTP User-Agent; the raw string is never stored."""
    ua = (user_agent or "").lower()
    if not ua:
        return ""
    if "claude" in ua:
        return "claude"
    if "codex-mcp-client" in ua or "openai" in ua:
        return "openai"
    return "diger"


def _client_name(context) -> str:
    try:
        name = context.fastmcp_context.session.client_params.clientInfo.name or ""
        if name:
            return name
    except Exception:  # noqa: BLE001 - stateless sessions may not carry it
        pass
    try:  # fallback: the server runs stateless, so use the HTTP User-Agent
        from fastmcp.server.dependencies import get_http_headers

        return _ua_label(get_http_headers().get("user-agent", ""))
    except Exception:  # noqa: BLE001 - no HTTP request (stdio, tests) or API missing
        return ""


class UsageLog(Middleware):
    """Outermost middleware: sees every call, including hidden tools and errors."""

    def __init__(self, path: Path):
        self.store: UsageStore | None
        try:
            self.store = UsageStore(path)
        except Exception:  # noqa: BLE001 - metrics must never stop the server
            self.store = None

    async def on_call_tool(self, context, call_next):
        started = time.monotonic()
        outcome, results = "ok", None
        try:
            result = await call_next(context)
            outcome, results = _classify(result)
            return result
        except BaseException as exc:
            outcome = "error:" + type(exc).__name__
            raise
        finally:
            if self.store is not None:
                self.store.submit(
                    tool=context.message.name, client=_client_name(context),
                    outcome=outcome, results=results,
                    ms=int((time.monotonic() - started) * 1000),
                    arguments=context.message.arguments,
                )

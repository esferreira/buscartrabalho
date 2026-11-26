"""Gerenciamento da quarentena de empresas pós-devolutiva negativa."""

from __future__ import annotations

import datetime
import re
import sqlite3
import unicodedata
from pathlib import Path
from typing import Optional
from urllib.parse import parse_qs, urlparse


def normalize_company_key(name: str) -> str:
    """Normaliza nome de empresa para deduplicação (sem acentos e sufixos entre parênteses)."""
    clean = re.split(r"[(/]", name or "")[0].strip()
    nfkd = unicodedata.normalize("NFKD", clean)
    ascii_only = "".join(ch for ch in nfkd if not unicodedata.combining(ch))
    return re.sub(r"\s+", " ", ascii_only).strip().lower()


def _parse_date(value: Optional[str]) -> Optional[datetime.date]:
    if not value:
        return None
    raw = str(value).strip()[:10]
    for fmt in ("%Y-%m-%d", "%d/%m/%Y"):
        try:
            return datetime.datetime.strptime(raw, fmt).date()
        except ValueError:
            continue
    return None


def _is_negative_closure(motivo: str) -> bool:
    m = (motivo or "").strip().lower()
    if not m or "declinado por mim" in m or "ghosting" in m or "sem retorno" in m:
        return False
    return any(tok in m for tok in ("recusado", "encerrad", "congelad", "preenchid", "negativa"))


def _load_db_rejections(db_path: Path) -> list[dict]:
    if not db_path.exists():
        return []
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            """
            SELECT empresa, cargo, motivo_encerramento, data_encerramento, data_resposta
            FROM candidaturas
            WHERE status_andamento = 'Encerrada'
            """
        ).fetchall()
    finally:
        conn.close()

    items = []
    for r in rows:
        motivo = r["motivo_encerramento"] or ""
        if not _is_negative_closure(motivo):
            continue
        dt_neg = _parse_date(r["data_encerramento"]) or _parse_date(r["data_resposta"])
        if not dt_neg:
            continue
        items.append(
            {
                "empresa": (r["empresa"] or "").strip(),
                "cargo": (r["cargo"] or "").strip(),
                "data_negativa": dt_neg,
                "motivo": motivo.strip(),
                "origem": "Painel SQLite",
            }
        )
    return items


def _load_markdown_rejections(md_path: Path) -> list[dict]:
    if not md_path.exists():
        return []
    lines = md_path.read_text(encoding="utf-8").splitlines()
    in_quarantine_section = False
    items = []

    for line in lines:
        stripped = line.strip()
        if stripped.startswith("## "):
            in_quarantine_section = "quarentena" in stripped.lower()
            continue
        if not in_quarantine_section or not stripped.startswith("|"):
            continue
        cols = [c.strip().strip("`*") for c in stripped.strip("|").split("|")]
        if len(cols) < 3:
            continue
        empresa, cargo, dt_raw = cols[0], cols[1], cols[2]
        if empresa.lower() in ("empresa", "---", "") or set(empresa) <= {"-", ":"}:
            continue
        dt_neg = _parse_date(dt_raw)
        if not dt_neg:
            continue
        origem = cols[4] if len(cols) >= 5 else "vagas_excluidas.md"
        items.append(
            {
                "empresa": empresa,
                "cargo": cargo,
                "data_negativa": dt_neg,
                "motivo": "Negativa registrada",
                "origem": origem,
            }
        )
    return items


def collect_quarantine(
    privado_dir: Path,
    days: int = 30,
    today: Optional[datetime.date] = None,
) -> list[dict]:
    """Retorna empresas em quarentena por negativa nos últimos `days` dias."""
    ref_today = today or datetime.date.today()
    db_items = _load_db_rejections(privado_dir / "candidaturas.db")
    md_items = _load_markdown_rejections(privado_dir / "vagas" / "vagas_excluidas.md")

    by_company: dict[str, dict] = {}
    for entry in db_items + md_items:
        dt_neg: datetime.date = entry["data_negativa"]
        release_dt = dt_neg + datetime.timedelta(days=days)
        if ref_today >= release_dt or dt_neg > ref_today:
            continue
        key = normalize_company_key(entry["empresa"])
        if not key:
            continue
        existing = by_company.get(key)
        if not existing or dt_neg > existing["data_negativa_date"]:
            by_company[key] = {
                "empresa": entry["empresa"],
                "cargo": entry["cargo"],
                "data_negativa": dt_neg.isoformat(),
                "data_negativa_date": dt_neg,
                "libera_em": release_dt.isoformat(),
                "dias_passados": (ref_today - dt_neg).days,
                "dias_restantes": (release_dt - ref_today).days,
                "motivo": entry["motivo"],
                "origem": entry["origem"],
            }
        elif entry["origem"] not in existing["origem"]:
            existing["origem"] = f"{existing['origem']} + {entry['origem']}"

    result = sorted(
        by_company.values(),
        key=lambda x: (x["data_negativa"], x["empresa"].lower()),
        reverse=True,
    )
    for item in result:
        item.pop("data_negativa_date", None)
    return result


_GENERIC_CAREER_PATHS = {
    "",
    "/",
    "/vagas",
    "/jobs",
    "/carreira",
    "/carreiras",
    "/careers",
    "/oportunidades",
    "/opportunities",
}

_INDIVIDUAL_PATH_RE = re.compile(
    r"/(?:vagas|jobs|job|vaga|job_posting|vacancy|positions|oportunidades)/[^/]+",
    re.IGNORECASE,
)

_UUID_ATS_HOST_RE = re.compile(
    r"^(?:jobs\.lever\.co|jobs\.ashbyhq\.com)$",
    re.IGNORECASE,
)

_UUID_PATH_RE = re.compile(
    r"^/[^/]+/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)


def is_individual_job_url(url: str) -> bool:
    """Retorna True apenas se a URL apontar diretamente para uma vaga individual."""
    raw = (url or "").strip().strip("<>()[].,;")
    if not raw:
        return False
    if raw.lower().startswith("mailto:") and "@" in raw:
        return True

    parsed = urlparse(raw)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return False

    path_clean = (parsed.path or "").rstrip("/")
    if path_clean.lower() in _GENERIC_CAREER_PATHS:
        return False

    qs = parse_qs(parsed.query)
    if any(k in qs for k in ("gh_jid", "jobId", "vacancyId")):
        return True

    if _UUID_ATS_HOST_RE.match(parsed.netloc) and _UUID_PATH_RE.match(path_clean):
        return True

    return bool(_INDIVIDUAL_PATH_RE.search(path_clean))


def validate_search_markdown(
    search_path: Path,
    privado_dir: Path,
    days: int = 30,
) -> dict:
    """Valida se todas as vagas de um arquivo de busca possuem link individual e não violam a quarentena."""
    if not search_path.exists():
        return {"ok": False, "checked_count": 0, "quarantine_count": 0, "errors": [f"Arquivo não encontrado: {search_path}"], "entries": []}

    quarantined = collect_quarantine(privado_dir, days=days)
    blocked_map = {normalize_company_key(q["empresa"]): q for q in quarantined}

    lines = search_path.read_text(encoding="utf-8").splitlines()
    entries = []
    current: Optional[dict] = None

    for line in lines:
        stripped = line.strip()
        if stripped.startswith("## ") and any(tok in stripped.lower() for tok in ("descartad", "excluid", "removid")):
            break

        h3 = re.match(r"^###\s+(\d+)\.\s+(.+)$", stripped)
        if h3:
            if current:
                entries.append(current)
            title_part = h3.group(2)
            empresa = title_part.split("—")[-1].strip() if "—" in title_part else ""
            current = {"num": int(h3.group(1)), "empresa": empresa, "link": ""}
            continue

        num_line = re.match(r"^(\d+)\.\s+\*\*(?:Título|Cargo):\*\*", stripped)
        if num_line:
            if current:
                entries.append(current)
            emp_m = re.search(r"\*\*Empresa:\*\*\s*([^|\n]+)", stripped)
            link_m = re.search(r"\*\*Link:\*\*\s*(\S+)", stripped)
            current = {
                "num": int(num_line.group(1)),
                "empresa": emp_m.group(1).strip() if emp_m else "",
                "link": link_m.group(1).strip() if link_m else "",
            }
            continue

        if current:
            if not current["empresa"]:
                emp_m = re.search(r"\*\*Empresa:\*\*\s*(.+)$", stripped)
                if emp_m:
                    current["empresa"] = emp_m.group(1).strip()
            if not current["link"]:
                link_m = re.search(r"\*\*Link:\*\*\s*(\S+)", stripped)
                if link_m:
                    current["link"] = link_m.group(1).strip()

    if current:
        entries.append(current)

    errors = []
    for ent in entries:
        num = ent["num"]
        empresa = ent["empresa"]
        link = ent["link"]
        if not is_individual_job_url(link):
            errors.append(f"Item #{num} ({empresa}): link inválido ou genérico de portal ('{link}').")
        emp_key = normalize_company_key(empresa)
        for b_key, b_info in blocked_map.items():
            if emp_key and b_key and (emp_key == b_key or emp_key in b_key.split() or b_key in emp_key.split()):
                errors.append(
                    f"Item #{num} ({empresa}): empresa em quarentena até {b_info['libera_em']} "
                    f"(negativa em {b_info['data_negativa']})."
                )

    if not entries:
        errors.append("Nenhuma vaga encontrada no resultado principal do arquivo de busca.")

    return {
        "ok": len(errors) == 0,
        "checked_count": len(entries),
        "quarantine_count": len(quarantined),
        "errors": errors,
        "entries": entries,
    }

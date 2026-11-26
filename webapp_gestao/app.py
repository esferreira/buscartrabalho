import csv
import datetime
import email
from email.header import decode_header
from email.utils import parsedate_to_datetime
import html as html_lib
import imaplib
import json
import os
import re
import sqlite3
import statistics
import sys
import unicodedata
from pathlib import Path
from typing import List, Optional

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from src.scripts.quarantine import collect_quarantine

PRIVADO_DIR = BASE_DIR / "meu-emprego-novo-pipeline" / "privado"
TRACKER_CSV = PRIVADO_DIR / "tracker.csv"
DB_PATH = PRIVADO_DIR / "candidaturas.db"
WEBAPP_DIR = BASE_DIR / "webapp_gestao"


def _read_env_file(path: Path) -> dict:
    vals = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.strip().startswith("#"):
                k, v = line.split("=", 1)
                vals[k.strip()] = v.strip()
    return vals


def _load_runtime_profile() -> tuple[str, str, str]:
    env_vars = {}
    env_vars.update(_read_env_file(BASE_DIR / ".env"))
    env_vars.update(_read_env_file(PRIVADO_DIR / ".env"))

    person = os.environ.get("PERSON") or env_vars.get("PERSON") or "dev_procurando"
    cand_name = os.environ.get("CANDIDATE_NAME") or env_vars.get("CANDIDATE_NAME") or ""
    cand_email = os.environ.get("GMAIL_USER") or env_vars.get("GMAIL_USER") or ""

    resume_path = BASE_DIR / "data" / person / "resume.json"
    if resume_path.exists():
        try:
            basics = json.loads(resume_path.read_text(encoding="utf-8")).get("basics", {})
            if not cand_name:
                cand_name = (basics.get("name") or "").strip()
            if not cand_email:
                cand_email = (basics.get("email") or "").strip()
        except Exception:
            pass
    return person, cand_name, cand_email


ACTIVE_PERSON, CANDIDATE_NAME, CANDIDATE_EMAIL = _load_runtime_profile()
OUTPUTS_DIR = BASE_DIR / "outputs" / ACTIVE_PERSON
PRONTOS_DIR = OUTPUTS_DIR / "prontos_para_envio"

PRIVADO_DIR.mkdir(parents=True, exist_ok=True)
WEBAPP_DIR.mkdir(parents=True, exist_ok=True)

app = FastAPI(title="Painel de Gestão de Candidaturas")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

CANONICAL_STAGES = [
    "A enviar",
    "Enviada",
    "Em conversa",
    "Teste / Case",
    "Entrevista",
    "Proposta",
    "Encerrada",
]

LEGACY_STAGE_MAP = {
    "Pronto para enviar": "A enviar",
    "A enviar": "A enviar",
    "Candidatura Enviada": "Enviada",
    "Em Triagem / Visualizado": "Enviada",
    "Enviada": "Enviada",
    "Responderam / Contato Inicial": "Em conversa",
    "Em conversa": "Em conversa",
    "Teste Técnico / Case": "Teste / Case",
    "Teste / Case": "Teste / Case",
    "Entrevista com IA": "Entrevista",
    "Entrevista com RH / Recrutador": "Entrevista",
    "Entrevista Técnica / Gestor": "Entrevista",
    "Entrevista": "Entrevista",
    "Proposta Recebida": "Proposta",
    "Contratado": "Proposta",
    "Proposta": "Proposta",
    "Recusado pela Empresa": "Encerrada",
    "Sem Retorno (Ghosting)": "Encerrada",
    "Declinado por Mim": "Encerrada",
    "Encerrada": "Encerrada",
}


def normalize_stage(raw_status: Optional[str]) -> str:
    if not raw_status:
        return "A enviar"
    return LEGACY_STAGE_MAP.get(raw_status.strip(), "Enviada")


def derive_flags(stage: str, old_row: dict, updates: dict) -> dict:
    """Unifica o modelo de estado: respondeu e fez_entrevista são derivados do estágio e eventos."""
    eff_tipo = updates.get("tipo_entrevista", old_row.get("tipo_entrevista") or "Nenhuma")
    if stage == "A enviar":
        updates["respondeu"] = 0
        updates["fez_entrevista"] = 0
    elif stage == "Enviada":
        # Só mantém respondeu=1 se já tinha data_resposta explícita ou entrevista
        if eff_tipo != "Nenhuma":
            updates["respondeu"] = 1
            updates["fez_entrevista"] = 1
        else:
            updates["respondeu"] = 0
            updates["fez_entrevista"] = 0
    elif stage in ("Em conversa", "Teste / Case"):
        updates["respondeu"] = 1
        updates["fez_entrevista"] = 1 if eff_tipo != "Nenhuma" else 0
    elif stage in ("Entrevista", "Proposta"):
        updates["respondeu"] = 1
        updates["fez_entrevista"] = 1
        if eff_tipo in ("Nenhuma", "", None):
            updates["tipo_entrevista"] = "Pessoa (RH / Recrutador)"
    return updates


def get_db():
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    return conn


def detect_platform(url: str, modalidade: str) -> str:
    u = (url or "").lower()
    m = (modalidade or "").lower()
    if "inhire.app" in u or "inhire" in m:
        return "InHire"
    if "solides.com" in u or "solides" in m:
        return "Solides"
    if "recrut.ai" in u or "recrut" in m:
        return "Recrut.ai"
    if "digai" in u or "digai" in m:
        return "DigAI"
    if "mailto:" in u:
        return "E-mail"
    if "bees.com" in u or "greenhouse" in u:
        return "Greenhouse"
    if "keyrus" in u or "teamtailor" in u:
        return "Teamtailor"
    return "Direto"


def find_output_folder_and_files(item_num: Optional[int], pdf_name: str):
    pasta_output = ""
    carta_pdf = ""
    resolved_cv = pdf_name if (pdf_name and pdf_name.lower().endswith(".pdf")) else ""
    if item_num is not None and OUTPUTS_DIR.exists():
        pattern_suffix = f"_item_{item_num}"
        for d in OUTPUTS_DIR.iterdir():
            if d.is_dir() and d.name.endswith(pattern_suffix):
                pasta_output = d.name
                break
        if PRONTOS_DIR.exists():
            for f in PRONTOS_DIR.iterdir():
                if not f.is_file():
                    continue
                fname_low = f.name.lower()
                if fname_low.startswith("carta_") and f"item_{item_num}." in fname_low:
                    carta_pdf = f.name
                elif fname_low.startswith("curriculo_") and f"item_{item_num}." in fname_low:
                    resolved_cv = f.name
    return pasta_output, carta_pdf, resolved_cv


def parse_date_safe(date_str: Optional[str]) -> Optional[datetime.date]:
    if not date_str:
        return None
    s = str(date_str).strip()[:10]
    for fmt in ("%Y-%m-%d", "%d/%m/%Y"):
        try:
            return datetime.datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


def format_date_br(date_str: Optional[str]) -> str:
    dt = parse_date_safe(date_str)
    return dt.strftime("%d/%m/%Y") if dt else "—"


def format_relative_days(days: int, stage: str) -> str:
    if stage == "A enviar":
        return "Não enviada"
    if days <= 0:
        return "Hoje"
    if days == 1:
        return "Há 1 dia"
    return f"Há {days} dias"


def init_db():
    conn = get_db()
    cur = conn.cursor()
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS candidaturas (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            item_numero INTEGER UNIQUE,
            empresa TEXT NOT NULL,
            cargo TEXT NOT NULL,
            modalidade TEXT DEFAULT '100% Remoto',
            plataforma TEXT DEFAULT '',
            nota_ats REAL,
            data_geracao TEXT DEFAULT '',
            data_candidatura TEXT DEFAULT '',
            data_resposta TEXT DEFAULT '',
            data_entrevista TEXT DEFAULT '',
            data_encerramento TEXT DEFAULT '',
            status_andamento TEXT DEFAULT 'A enviar',
            motivo_encerramento TEXT DEFAULT '',
            link_acao TEXT DEFAULT '',
            respondeu INTEGER DEFAULT 0,
            canal_resposta TEXT DEFAULT 'Não informado',
            fez_entrevista INTEGER DEFAULT 0,
            tipo_entrevista TEXT DEFAULT 'Nenhuma',
            num_entrevistas INTEGER DEFAULT 0,
            contato_recrutador TEXT DEFAULT '',
            pretensao_salarial TEXT DEFAULT '',
            arquivo_curriculo TEXT DEFAULT '',
            arquivo_carta TEXT DEFAULT '',
            pasta_output TEXT DEFAULT '',
            link_vaga TEXT DEFAULT '',
            observacoes TEXT DEFAULT '',
            anotacoes_entrevista TEXT DEFAULT '',
            updated_at TEXT DEFAULT ''
        )
        """
    )
    # Garantir colunas novas caso tabela já exista
    existing_cols = {r[1] for r in cur.execute("PRAGMA table_info(candidaturas)").fetchall()}
    if "motivo_encerramento" not in existing_cols:
        cur.execute("ALTER TABLE candidaturas ADD COLUMN motivo_encerramento TEXT DEFAULT ''")
    if "link_acao" not in existing_cols:
        cur.execute("ALTER TABLE candidaturas ADD COLUMN link_acao TEXT DEFAULT ''")

    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS historico_eventos (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            candidatura_id INTEGER NOT NULL,
            data_evento TEXT NOT NULL,
            tipo_evento TEXT NOT NULL,
            descricao TEXT NOT NULL,
            FOREIGN KEY(candidatura_id) REFERENCES candidaturas(id) ON DELETE CASCADE
        )
        """
    )

    # Migrar status legados para os 7 estágios canônicos e higienizar dados
    rows = cur.execute("SELECT * FROM candidaturas").fetchall()
    for r in rows:
        d = dict(r)
        old_st = d.get("status_andamento") or "A enviar"
        new_st = normalize_stage(old_st)
        motivo = d.get("motivo_encerramento") or ""
        if old_st in ("Recusado pela Empresa", "Sem Retorno (Ghosting)", "Declinado por Mim") and not motivo:
            motivo = old_st

        nota_ats = d.get("nota_ats")
        if nota_ats is not None and float(nota_ats) <= 0:
            nota_ats = None

        link_acao = d.get("link_acao") or ""

        flags = derive_flags(new_st, d, {})
        cur.execute(
            """
            UPDATE candidaturas
            SET status_andamento = ?, motivo_encerramento = ?, nota_ats = ?, link_acao = ?,
                respondeu = ?, fez_entrevista = ?, tipo_entrevista = ?
            WHERE id = ?
            """,
            (
                new_st,
                motivo,
                nota_ats,
                link_acao,
                flags.get("respondeu", d.get("respondeu", 0)),
                flags.get("fez_entrevista", d.get("fez_entrevista", 0)),
                flags.get("tipo_entrevista", d.get("tipo_entrevista", "Nenhuma")),
                d["id"],
            ),
        )

    conn.commit()
    conn.close()
    sync_from_tracker()


def sync_from_tracker() -> dict:
    """Importa novos itens do tracker.csv validando estritamente número de colunas, links e nota ATS."""
    if not TRACKER_CSV.exists():
        return {"imported": 0, "updated_links": 0, "warnings": []}

    conn = get_db()
    cur = conn.cursor()
    imported = 0
    updated_links = 0
    warnings = []
    now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    with open(TRACKER_CSV, mode="r", encoding="utf-8") as f:
        reader = csv.reader(f)
        headers = next(reader, None)
        if not headers:
            conn.close()
            return {"imported": 0, "updated_links": 0, "warnings": ["Cabeçalho ausente no tracker.csv"]}

        expected_len = len(headers)
        for line_idx, raw_row in enumerate(reader, start=2):
            if not raw_row or not any(c.strip() for c in raw_row):
                continue
            if len(raw_row) != expected_len:
                warnings.append(
                    f"Linha {line_idx} ignorada: esperadas {expected_len} colunas, encontradas {len(raw_row)}."
                )
                continue

            row = dict(zip(headers, raw_row))
            item_raw = (row.get("item") or "").strip()
            if not item_raw.isdigit():
                continue
            item_num = int(item_raw)
            empresa = (row.get("empresa") or "").strip()
            cargo = (row.get("cargo") or "").strip()
            modalidade = (row.get("modalidade") or "100% Remoto").strip()

            ats_str = (row.get("nota_ats") or "").strip()
            nota_ats: Optional[float] = None
            if ats_str:
                try:
                    val = float(ats_str)
                    if val > 0:
                        nota_ats = val
                except ValueError:
                    nota_ats = None

            data_geracao = (row.get("data_geracao") or "").strip()
            arquivo_curriculo = (row.get("arquivo_curriculo") or "").strip()
            link_vaga = (row.get("link_vaga") or "").strip()
            if link_vaga and not (link_vaga.startswith("http://") or link_vaga.startswith("https://") or link_vaga.startswith("mailto:")):
                warnings.append(f"Item #{item_num}: link_vaga inválido ('{link_vaga}') limpo.")
                link_vaga = ""

            status_csv = normalize_stage(row.get("status_candidatura"))
            observacoes = (row.get("observacoes") or "").strip()

            plataforma = detect_platform(link_vaga, modalidade)
            pasta_output, arquivo_carta, resolved_cv = find_output_folder_and_files(item_num, arquivo_curriculo)
            arquivo_curriculo = resolved_cv or (arquivo_curriculo if arquivo_curriculo.endswith(".pdf") else "")

            cur.execute(
                "SELECT id, pasta_output, arquivo_carta, arquivo_curriculo FROM candidaturas WHERE item_numero = ?",
                (item_num,),
            )
            existing = cur.fetchone()
            if not existing:
                flags = derive_flags(status_csv, {}, {})
                cur.execute(
                    """
                    INSERT INTO candidaturas (
                        item_numero, empresa, cargo, modalidade, plataforma, nota_ats,
                        data_geracao, data_candidatura, status_andamento,
                        respondeu, fez_entrevista, tipo_entrevista,
                        arquivo_curriculo, arquivo_carta, pasta_output,
                        link_vaga, observacoes, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        item_num,
                        empresa,
                        cargo,
                        modalidade,
                        plataforma,
                        nota_ats,
                        data_geracao,
                        data_geracao,
                        status_csv,
                        flags.get("respondeu", 0),
                        flags.get("fez_entrevista", 0),
                        flags.get("tipo_entrevista", "Nenhuma"),
                        arquivo_curriculo,
                        arquivo_carta,
                        pasta_output,
                        link_vaga,
                        observacoes,
                        now_str,
                    ),
                )
                cand_id = cur.lastrowid
                cur.execute(
                    """
                    INSERT INTO historico_eventos (candidatura_id, data_evento, tipo_evento, descricao)
                    VALUES (?, ?, 'CRIACAO', ?)
                    """,
                    (cand_id, now_str, f"Candidatura adicionada ao painel ({status_csv})."),
                )
                imported += 1
            else:
                if (
                    (not existing["pasta_output"] and pasta_output)
                    or (not existing["arquivo_carta"] and arquivo_carta)
                    or (resolved_cv and existing["arquivo_curriculo"] != resolved_cv)
                ):
                    cur.execute(
                        "UPDATE candidaturas SET pasta_output = ?, arquivo_carta = ?, arquivo_curriculo = ? WHERE id = ?",
                        (
                            pasta_output or existing["pasta_output"],
                            arquivo_carta or existing["arquivo_carta"],
                            resolved_cv or existing["arquivo_curriculo"],
                            existing["id"],
                        ),
                    )
                    updated_links += 1

    conn.commit()
    conn.close()
    return {"imported": imported, "updated_links": updated_links, "warnings": warnings}


FOLLOWUP_DIAS = 10  # dias sem resposta até sugerir cobrar retorno
MARCOS_TESTE = ("TESTE_ENTREGUE", "TESTE_REABERTO")


def load_test_milestones(cur, cand_id: Optional[int] = None) -> dict:
    """Para cada candidatura, devolve a data (YYYY-MM-DD) da entrega do teste, se a
    entrega for o marco mais recente. Um TESTE_REABERTO ou uma nova entrada no estágio
    'Teste / Case' depois da entrega anulam a entrega (nova rodada de teste)."""
    sql = (
        "SELECT candidatura_id, data_evento, tipo_evento, descricao FROM historico_eventos "
        "WHERE (tipo_evento IN ('TESTE_ENTREGUE', 'TESTE_REABERTO') "
        "OR (tipo_evento = 'ESTAGIO' AND descricao LIKE '%para ''Teste / Case''%'))"
    )
    params: tuple = ()
    if cand_id is not None:
        sql += " AND candidatura_id = ?"
        params = (cand_id,)
    sql += " ORDER BY id"  # ordem de registro = a última decisão do usuário vale
    ultimo: dict = {}
    for r in cur.execute(sql, params).fetchall():
        ultimo[r["candidatura_id"]] = (r["tipo_evento"], str(r["data_evento"])[:10])
    return {cid: dt for cid, (tipo, dt) in ultimo.items() if tipo == "TESTE_ENTREGUE"}


def compute_next_action(d: dict, tempo_dias: int) -> dict:
    stage = d.get("status_andamento") or "A enviar"
    link_acao = d.get("link_acao") or ""

    if stage == "A enviar":
        return {
            "texto": "Enviar currículo",
            "tipo": "enviar",
            "urgente": True,
            "link": d.get("link_vaga") or "",
        }
    if stage == "Teste / Case" and d.get("teste_entregue"):
        # A bola está com a empresa: o relógio de follow-up conta a partir da entrega
        dias = d.get("dias_aguardando") or 0
        if dias >= FOLLOWUP_DIAS:
            return {
                "texto": f"Cobrar retorno do teste ({dias} dias)",
                "tipo": "followup",
                "urgente": True,
                "link": "",
            }
        return {
            "texto": "Aguardar retorno do teste",
            "tipo": "aguardar",
            "urgente": False,
            "link": "",
        }
    if stage == "Teste / Case":
        label = (
            "Realizar teste comportamental"
            if ("solides" in link_acao.lower() or "profiler" in link_acao.lower())
            else "Responder questionário da vaga"
        )
        return {
            "texto": label,
            "tipo": "teste",
            "urgente": True,
            "link": link_acao or d.get("link_vaga") or "",
        }
    if stage == "Entrevista":
        tipo_ent = d.get("tipo_entrevista") or ""
        if "IA" in tipo_ent:
            return {
                "texto": "Aguardar retorno da entrevista IA",
                "tipo": "entrevista",
                "urgente": False,
                "link": "",
            }
        return {
            "texto": "Preparar com Guia de Entrevista",
            "tipo": "entrevista",
            "urgente": True,
            "link": "",
        }
    if stage == "Em conversa":
        return {
            "texto": "Responder recrutador / alinhar agenda",
            "tipo": "conversa",
            "urgente": True,
            "link": "",
        }
    if stage == "Proposta":
        return {
            "texto": "Avaliar proposta",
            "tipo": "proposta",
            "urgente": True,
            "link": "",
        }
    if stage == "Encerrada":
        return {
            "texto": d.get("motivo_encerramento") or "Processo encerrado",
            "tipo": "encerrada",
            "urgente": False,
            "link": "",
        }
    # Enviada
    if tempo_dias >= 21:
        return {
            "texto": "Sem retorno há 21+ dias · Arquivar?",
            "tipo": "arquivar",
            "urgente": True,
            "link": "",
        }
    if tempo_dias >= FOLLOWUP_DIAS:
        return {
            "texto": "Cobrar retorno (follow-up)",
            "tipo": "followup",
            "urgente": True,
            "link": "",
        }
    return {
        "texto": "Aguardar triagem",
        "tipo": "aguardar",
        "urgente": False,
        "link": "",
    }


def enrich_row(row: sqlite3.Row, last_event_map: dict, test_map: Optional[dict] = None) -> dict:
    d = dict(row)
    today = datetime.date.today()

    if test_map is None:
        conn_m = get_db()
        test_map = load_test_milestones(conn_m.cursor(), d["id"])
        conn_m.close()

    stage = normalize_stage(d.get("status_andamento"))
    d["status_andamento"] = stage

    ref_date = parse_date_safe(d.get("data_candidatura")) or parse_date_safe(d.get("data_geracao"))
    end_date = parse_date_safe(d.get("data_encerramento"))

    is_closed = stage == "Encerrada"

    if ref_date:
        target_end = end_date if (is_closed and end_date) else today
        tempo_dias = max(0, (target_end - ref_date).days)
    else:
        tempo_dias = 0

    d["tempo_dias"] = tempo_dias
    d["enviada_relativo"] = format_relative_days(tempo_dias, stage)
    d["data_candidatura_br"] = format_date_br(d.get("data_candidatura") or d.get("data_geracao"))
    d["data_resposta_br"] = format_date_br(d.get("data_resposta"))
    d["data_entrevista_br"] = format_date_br(d.get("data_entrevista"))
    d["is_closed"] = is_closed

    # Último contato
    last_ev_date_str = last_event_map.get(d["id"]) or d.get("data_entrevista") or d.get("data_resposta") or d.get("data_candidatura")
    last_dt = parse_date_safe(last_ev_date_str)
    if last_dt:
        diff_last = max(0, (today - last_dt).days)
        d["ultimo_contato_relativo"] = "Hoje" if diff_last == 0 else ("Ontem" if diff_last == 1 else f"Há {diff_last} dias")
        d["ultimo_contato_br"] = last_dt.strftime("%d/%m/%Y")
    else:
        d["ultimo_contato_relativo"] = "—"
        d["ultimo_contato_br"] = "—"

    # Teste entregue: a partir daqui a espera é da empresa, e o follow-up conta da entrega
    entregue_dt = parse_date_safe(test_map.get(d["id"])) if stage == "Teste / Case" else None
    d["teste_entregue"] = bool(entregue_dt)
    d["teste_entregue_em"] = entregue_dt.isoformat() if entregue_dt else ""
    d["teste_entregue_br"] = entregue_dt.strftime("%d/%m/%Y") if entregue_dt else ""
    d["dias_aguardando"] = max(0, (today - entregue_dt).days) if entregue_dt else tempo_dias

    d["proxima_acao"] = compute_next_action(d, tempo_dias)

    d["has_interview_prep"] = bool(
        d.get("pasta_output") and (OUTPUTS_DIR / d["pasta_output"] / "interview_prep.md").exists()
    )
    d["has_rating_report"] = bool(
        d.get("pasta_output") and (OUTPUTS_DIR / d["pasta_output"] / "rating_report.md").exists()
    )
    d["has_coverage_review"] = bool(
        d.get("pasta_output") and (OUTPUTS_DIR / d["pasta_output"] / "coverage_review.md").exists()
    )
    return d


def build_hoje_summary(rows: List[dict]) -> dict:
    testes_pendentes = [
        r for r in rows if r["status_andamento"] == "Teste / Case" and not r.get("teste_entregue")
    ]
    entrevistas_ativas = [r for r in rows if r["status_andamento"] == "Entrevista"]
    prontas_enviar = [r for r in rows if r["status_andamento"] == "A enviar"]
    cobrar_retorno = [
        r
        for r in rows
        if (r["status_andamento"] == "Enviada" and FOLLOWUP_DIAS <= r["tempo_dias"] < 21)
        or (r.get("teste_entregue") and r["dias_aguardando"] >= FOLLOWUP_DIAS)
    ]
    sem_atualizacao_21 = [
        r for r in rows if r["status_andamento"] == "Enviada" and r["tempo_dias"] >= 21
    ]

    cards = []
    if testes_pendentes:
        cards.append(
            {
                "id": "testes",
                "titulo": "Testes e questionários pendentes",
                "contagem": len(testes_pendentes),
                "tom": "amber",
                "descricao": ", ".join(f"{r['empresa']}" for r in testes_pendentes[:3]),
                "acao_label": "Ver pendências",
                "filtro_alvo": "Teste / Case",
                "itens": [
                    {
                        "id": r["id"],
                        "empresa": r["empresa"],
                        "cargo": r["cargo"],
                        "link": r["proxima_acao"]["link"],
                        "texto_acao": r["proxima_acao"]["texto"],
                    }
                    for r in testes_pendentes
                ],
            }
        )
    if entrevistas_ativas:
        cards.append(
            {
                "id": "entrevistas",
                "titulo": "Em fase de entrevista",
                "contagem": len(entrevistas_ativas),
                "tom": "emerald",
                "descricao": ", ".join(f"{r['empresa']} ({'IA' if 'IA' in (r.get('tipo_entrevista') or '') else 'Pessoa'})" for r in entrevistas_ativas[:3]),
                "acao_label": "Abrir entrevistas",
                "filtro_alvo": "Entrevista",
                "itens": [
                    {
                        "id": r["id"],
                        "empresa": r["empresa"],
                        "cargo": r["cargo"],
                        "has_guia": r["has_interview_prep"],
                    }
                    for r in entrevistas_ativas
                ],
            }
        )
    if prontas_enviar:
        cards.append(
            {
                "id": "a_enviar",
                "titulo": "Prontas para enviar",
                "contagem": len(prontas_enviar),
                "tom": "indigo",
                "descricao": f"{len(prontas_enviar)} currículos gerados aguardando envio ou confirmação",
                "acao_label": "Filtrar a enviar",
                "filtro_alvo": "A enviar",
                "itens": [
                    {
                        "id": r["id"],
                        "empresa": r["empresa"],
                        "cargo": r["cargo"],
                        "link": r.get("link_vaga") or "",
                    }
                    for r in prontas_enviar[:4]
                ],
            }
        )
    if cobrar_retorno:
        cards.append(
            {
                "id": "followup",
                "titulo": f"Cobrar retorno ({FOLLOWUP_DIAS}+ dias)",
                "contagem": len(cobrar_retorno),
                "tom": "amber",
                "descricao": ", ".join(f"{r['empresa']} ({r['dias_aguardando']}d)" for r in cobrar_retorno[:3]),
                "acao_label": "Copiar follow-up",
                "filtro_alvo": "followup",
                "itens": [
                    {
                        "id": r["id"],
                        "empresa": r["empresa"],
                        "cargo": r["cargo"],
                        "dias": r["dias_aguardando"],
                        "motivo": "teste entregue" if r.get("teste_entregue") else "candidatura enviada",
                    }
                    for r in cobrar_retorno
                ],
            }
        )
    if sem_atualizacao_21:
        cards.append(
            {
                "id": "estagnadas",
                "titulo": "Sem atualização há 21+ dias",
                "contagem": len(sem_atualizacao_21),
                "tom": "neutral",
                "descricao": "Sugestão: mover para Encerrada (Sem retorno)",
                "acao_label": "Revisar",
                "filtro_alvo": "estagnadas",
                "itens": [{"id": r["id"], "empresa": r["empresa"]} for r in sem_atualizacao_21],
            }
        )

    return {
        "tudo_em_dia": len(cards) == 0,
        "total_acoes": sum(c["contagem"] for c in cards),
        "cards": cards,
    }


def build_funnel_and_metrics(rows: List[dict]) -> dict:
    total = len(rows)
    a_enviar = sum(1 for r in rows if r["status_andamento"] == "A enviar")
    enviadas_total = sum(1 for r in rows if r["status_andamento"] != "A enviar")
    responderam_total = sum(
        1
        for r in rows
        if r["status_andamento"] in ("Em conversa", "Teste / Case", "Entrevista", "Proposta")
        or r.get("respondeu") == 1
    )
    entrevista_total = sum(
        1
        for r in rows
        if r["status_andamento"] in ("Entrevista", "Proposta") or r.get("fez_entrevista") == 1
    )
    proposta_total = sum(1 for r in rows if r["status_andamento"] == "Proposta")
    encerradas_total = sum(1 for r in rows if r["status_andamento"] == "Encerrada")

    # Taxas de passagem
    taxa_envio_para_resposta = round((responderam_total / enviadas_total) * 100, 1) if enviadas_total else 0.0
    taxa_resposta_para_entrevista = (
        round((entrevista_total / responderam_total) * 100, 1) if responderam_total else 0.0
    )
    taxa_entrevista_para_proposta = (
        round((proposta_total / entrevista_total) * 100, 1) if entrevista_total else 0.0
    )

    # Tempo mediano até a 1ª resposta
    tempos_resposta = []
    for r in rows:
        d_cand = parse_date_safe(r.get("data_candidatura"))
        d_resp = parse_date_safe(r.get("data_resposta")) or parse_date_safe(r.get("data_entrevista"))
        if d_cand and d_resp and d_resp >= d_cand:
            tempos_resposta.append((d_resp - d_cand).days)
    mediana_resposta = round(statistics.median(tempos_resposta), 1) if tempos_resposta else None

    # Nota ATS média apenas das vagas com nota_ats válida
    notas_validas = [float(r["nota_ats"]) for r in rows if r.get("nota_ats") is not None and float(r["nota_ats"]) > 0]
    media_ats = round(sum(notas_validas) / len(notas_validas), 1) if notas_validas else None

    # Contagens por aba
    contagem_abas = {
        "all": total,
        "A enviar": a_enviar,
        "em_andamento": sum(
            1 for r in rows if r["status_andamento"] in ("Enviada", "Em conversa", "Teste / Case")
        ),
        "Teste / Case": sum(1 for r in rows if r["status_andamento"] == "Teste / Case"),
        "Entrevista": sum(1 for r in rows if r["status_andamento"] in ("Entrevista", "Proposta")),
        "Encerrada": encerradas_total,
    }

    return {
        "funil": {
            "total": total,
            "a_enviar": a_enviar,
            "enviadas": enviadas_total,
            "responderam": responderam_total,
            "entrevistas": entrevista_total,
            "propostas": proposta_total,
            "taxa_resposta": taxa_envio_para_resposta,
            "taxa_entrevista": taxa_resposta_para_entrevista,
            "taxa_proposta": taxa_entrevista_para_proposta,
        },
        "metricas_apoio": {
            "mediana_dias_resposta": mediana_resposta,
            "media_ats": media_ats,
            "total_com_ats": len(notas_validas),
            "entrevistas_ia": sum(
                1 for r in rows if r.get("fez_entrevista") == 1 and "IA" in (r.get("tipo_entrevista") or "")
            ),
            "entrevistas_pessoa": sum(
                1 for r in rows if r.get("fez_entrevista") == 1 and "Pessoa" in (r.get("tipo_entrevista") or "")
            ),
        },
        "abas": contagem_abas,
    }


class CandidaturaUpdate(BaseModel):
    empresa: Optional[str] = None
    cargo: Optional[str] = None
    modalidade: Optional[str] = None
    plataforma: Optional[str] = None
    nota_ats: Optional[float] = None
    data_candidatura: Optional[str] = None
    data_resposta: Optional[str] = None
    data_entrevista: Optional[str] = None
    data_encerramento: Optional[str] = None
    status_andamento: Optional[str] = None
    motivo_encerramento: Optional[str] = None
    link_acao: Optional[str] = None
    respondeu: Optional[int] = None
    canal_resposta: Optional[str] = None
    fez_entrevista: Optional[int] = None
    tipo_entrevista: Optional[str] = None
    num_entrevistas: Optional[int] = None
    contato_recrutador: Optional[str] = None
    pretensao_salarial: Optional[str] = None
    link_vaga: Optional[str] = None
    observacoes: Optional[str] = None
    anotacoes_entrevista: Optional[str] = None


class BatchStageUpdate(BaseModel):
    ids: List[int]
    status_andamento: str


class CandidaturaCreate(BaseModel):
    item_numero: Optional[int] = None
    empresa: str
    cargo: str
    modalidade: str = "100% Remoto"
    plataforma: str = "Direto"
    nota_ats: Optional[float] = None
    data_candidatura: str = ""
    status_andamento: str = "Enviada"
    link_vaga: str = ""
    contato_recrutador: str = ""
    pretensao_salarial: str = ""
    observacoes: str = ""


class EventoCreate(BaseModel):
    tipo_evento: str = "NOTA"
    descricao: str


@app.on_event("startup")
def on_startup():
    init_db()


@app.get("/", response_class=HTMLResponse)
def read_index():
    index_path = WEBAPP_DIR / "index.html"
    if not index_path.exists():
        return HTMLResponse("<h1>index.html não encontrado</h1>", status_code=404)
    return HTMLResponse(index_path.read_text(encoding="utf-8"))


def fetch_all_enriched() -> List[dict]:
    conn = get_db()
    cur = conn.cursor()
    last_ev_rows = cur.execute(
        "SELECT candidatura_id, MAX(SUBSTR(data_evento, 1, 10)) as last_dt FROM historico_eventos GROUP BY candidatura_id"
    ).fetchall()
    last_ev_map = {r["candidatura_id"]: r["last_dt"] for r in last_ev_rows}
    test_map = load_test_milestones(cur)

    cur.execute("SELECT * FROM candidaturas ORDER BY COALESCE(item_numero, 9999) DESC, id DESC")
    rows = [enrich_row(r, last_ev_map, test_map) for r in cur.fetchall()]
    conn.close()
    return rows


def build_quarantine_list(days: int = 30) -> list[dict]:
    return collect_quarantine(PRIVADO_DIR, days=days)


@app.get("/api/candidaturas")
def listar_candidaturas():
    rows = fetch_all_enriched()
    hoje = build_hoje_summary(rows)
    resumo = build_funnel_and_metrics(rows)
    return {
        "candidato_nome": CANDIDATE_NAME,
        "hoje": hoje,
        "funil": resumo["funil"],
        "metricas_apoio": resumo["metricas_apoio"],
        "abas": resumo["abas"],
        "quarentena": build_quarantine_list(30),
        "items": rows,
    }


@app.get("/api/quarentena")
def listar_quarentena(days: int = 30):
    items = build_quarantine_list(days)
    return {"days": days, "count": len(items), "items": items}


@app.get("/api/hoje")
def obter_hoje():
    rows = fetch_all_enriched()
    return build_hoje_summary(rows)


@app.post("/api/sync")
def trigger_sync():
    res = sync_from_tracker()
    return {"status": "ok", **res}


@app.post("/api/candidaturas")
def criar_candidatura(payload: CandidaturaCreate):
    conn = get_db()
    cur = conn.cursor()
    now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    today_str = datetime.date.today().strftime("%Y-%m-%d")

    item_num = payload.item_numero
    if item_num is None:
        cur.execute("SELECT COALESCE(MAX(item_numero), 39) + 1 FROM candidaturas")
        item_num = cur.fetchone()[0]

    stage = normalize_stage(payload.status_andamento)
    flags = derive_flags(stage, {}, {})
    plat = payload.plataforma if payload.plataforma != "Direto" else detect_platform(payload.link_vaga, payload.modalidade)

    cur.execute(
        """
        INSERT INTO candidaturas (
            item_numero, empresa, cargo, modalidade, plataforma, nota_ats,
            data_geracao, data_candidatura, status_andamento,
            respondeu, fez_entrevista, tipo_entrevista,
            contato_recrutador, pretensao_salarial, link_vaga, observacoes, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            item_num,
            payload.empresa.strip(),
            payload.cargo.strip(),
            payload.modalidade.strip(),
            plat,
            payload.nota_ats,
            today_str,
            payload.data_candidatura or today_str,
            stage,
            flags.get("respondeu", 0),
            flags.get("fez_entrevista", 0),
            flags.get("tipo_entrevista", "Nenhuma"),
            payload.contato_recrutador.strip(),
            payload.pretensao_salarial.strip(),
            payload.link_vaga.strip(),
            payload.observacoes.strip(),
            now_str,
        ),
    )
    cand_id = cur.lastrowid
    cur.execute(
        "INSERT INTO historico_eventos (candidatura_id, data_evento, tipo_evento, descricao) VALUES (?, ?, 'CRIACAO', ?)",
        (cand_id, now_str, f"Candidatura criada manualmente no estágio '{stage}'."),
    )
    conn.commit()
    cur.execute("SELECT * FROM candidaturas WHERE id = ?", (cand_id,))
    new_row = enrich_row(cur.fetchone(), {cand_id: today_str})
    conn.close()
    return new_row


@app.post("/api/candidaturas/batch-stage")
def atualizar_lote(payload: BatchStageUpdate):
    if not payload.ids:
        return {"updated": 0}
    conn = get_db()
    cur = conn.cursor()
    now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    today_str = datetime.date.today().strftime("%Y-%m-%d")
    stage = normalize_stage(payload.status_andamento)

    updated = 0
    for cid in payload.ids:
        cur.execute("SELECT * FROM candidaturas WHERE id = ?", (cid,))
        r = cur.fetchone()
        if not r:
            continue
        old = dict(r)
        flags = derive_flags(stage, old, {})
        end_dt = today_str if stage == "Encerrada" else ""
        cur.execute(
            """
            UPDATE candidaturas
            SET status_andamento = ?, data_encerramento = ?, respondeu = ?, fez_entrevista = ?, tipo_entrevista = ?, updated_at = ?
            WHERE id = ?
            """,
            (
                stage,
                end_dt,
                flags.get("respondeu", old["respondeu"]),
                flags.get("fez_entrevista", old["fez_entrevista"]),
                flags.get("tipo_entrevista", old["tipo_entrevista"]),
                now_str,
                cid,
            ),
        )
        if old.get("status_andamento") != stage:
            cur.execute(
                "INSERT INTO historico_eventos (candidatura_id, data_evento, tipo_evento, descricao) VALUES (?, ?, 'ESTAGIO', ?)",
                (cid, now_str, f"Estágio alterado de '{old.get('status_andamento')}' para '{stage}'."),
            )
        updated += 1

    conn.commit()
    conn.close()
    return {"updated": updated}


@app.patch("/api/candidaturas/{cand_id}")
def atualizar_candidatura(cand_id: int, payload: CandidaturaUpdate):
    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT * FROM candidaturas WHERE id = ?", (cand_id,))
    old_row = cur.fetchone()
    if not old_row:
        conn.close()
        raise HTTPException(status_code=404, detail="Candidatura não encontrada")

    old = dict(old_row)
    updates = payload.dict(exclude_unset=True)
    if not updates:
        conn.close()
        return enrich_row(old_row, {})

    now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    today_str = datetime.date.today().strftime("%Y-%m-%d")

    if "status_andamento" in updates:
        stage = normalize_stage(updates["status_andamento"])
        updates["status_andamento"] = stage
        updates = derive_flags(stage, old, updates)

        if stage == "Encerrada":
            if not old.get("data_encerramento") and "data_encerramento" not in updates:
                updates["data_encerramento"] = today_str
        else:
            if old.get("data_encerramento") and "data_encerramento" not in updates:
                updates["data_encerramento"] = ""

        if stage in ("Em conversa", "Teste / Case", "Entrevista", "Proposta") and not old.get("data_resposta"):
            updates.setdefault("data_resposta", today_str)
        if stage == "Entrevista" and not old.get("data_entrevista"):
            updates.setdefault("data_entrevista", today_str)

    if "tipo_entrevista" in updates:
        t_ent = updates["tipo_entrevista"]
        if t_ent and t_ent != "Nenhuma":
            updates["respondeu"] = 1
            updates["fez_entrevista"] = 1
            if (old.get("status_andamento") in ("A enviar", "Enviada", "Em conversa", "Teste / Case")) and "status_andamento" not in updates:
                updates["status_andamento"] = "Entrevista"
            if not old.get("data_entrevista") and "data_entrevista" not in updates:
                updates["data_entrevista"] = today_str

    updates["updated_at"] = now_str

    set_clause = ", ".join(f"{k} = ?" for k in updates.keys())
    values = list(updates.values()) + [cand_id]
    cur.execute(f"UPDATE candidaturas SET {set_clause} WHERE id = ?", values)

    # Registrar eventos relevantes na linha do tempo
    eventos_log = []
    if "status_andamento" in updates and updates["status_andamento"] != old.get("status_andamento"):
        eventos_log.append(
            ("ESTAGIO", f"Estágio alterado de '{old.get('status_andamento')}' para '{updates['status_andamento']}'.")
        )
    if "tipo_entrevista" in updates and updates["tipo_entrevista"] != old.get("tipo_entrevista"):
        eventos_log.append(("ENTREVISTA", f"Modalidade de entrevista: {updates['tipo_entrevista']}."))

    for t_ev, desc in eventos_log:
        cur.execute(
            "INSERT INTO historico_eventos (candidatura_id, data_evento, tipo_evento, descricao) VALUES (?, ?, ?, ?)",
            (cand_id, now_str, t_ev, desc),
        )

    conn.commit()
    cur.execute("SELECT * FROM candidaturas WHERE id = ?", (cand_id,))
    updated_row = enrich_row(cur.fetchone(), {cand_id: today_str})
    conn.close()
    return updated_row


class TesteEntregueUpdate(BaseModel):
    entregue: bool = True
    data: Optional[str] = None  # YYYY-MM-DD; padrão = hoje


@app.post("/api/candidaturas/{cand_id}/teste-entregue")
def marcar_teste_entregue(cand_id: int, payload: TesteEntregueUpdate):
    """Marca (ou desmarca) o teste/questionário como entregue. Não muda o estágio:
    a vaga continua em 'Teste / Case' até a empresa responder."""
    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT * FROM candidaturas WHERE id = ?", (cand_id,))
    row = cur.fetchone()
    if not row:
        conn.close()
        raise HTTPException(status_code=404, detail="Candidatura não encontrada")
    if normalize_stage(row["status_andamento"]) != "Teste / Case":
        conn.close()
        raise HTTPException(status_code=400, detail="A vaga não está no estágio Teste / Case")

    dia = parse_date_safe(payload.data) or datetime.date.today()
    hora = datetime.datetime.now().strftime("%H:%M:%S")
    data_evento = f"{dia.isoformat()} {hora}"
    if payload.entregue:
        tipo, desc = "TESTE_ENTREGUE", f"Teste / questionário entregue em {dia.strftime('%d/%m/%Y')}. Aguardando retorno da empresa."
    else:
        tipo, desc = "TESTE_REABERTO", "Teste marcado como pendente novamente."
    cur.execute(
        "INSERT INTO historico_eventos (candidatura_id, data_evento, tipo_evento, descricao) VALUES (?, ?, ?, ?)",
        (cand_id, data_evento, tipo, desc),
    )
    cur.execute(
        "UPDATE candidaturas SET updated_at = ? WHERE id = ?",
        (datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), cand_id),
    )
    conn.commit()
    cur.execute("SELECT * FROM candidaturas WHERE id = ?", (cand_id,))
    updated = enrich_row(cur.fetchone(), {cand_id: dia.isoformat()})
    conn.close()
    return updated


@app.get("/api/candidaturas/{cand_id}/eventos")
def listar_eventos(cand_id: int):
    conn = get_db()
    cur = conn.cursor()
    cur.execute(
        "SELECT * FROM historico_eventos WHERE candidatura_id = ? ORDER BY id DESC",
        (cand_id,),
    )
    evs = [dict(r) for r in cur.fetchall()]
    conn.close()
    return evs


@app.post("/api/candidaturas/{cand_id}/eventos")
def adicionar_evento(cand_id: int, payload: EventoCreate):
    conn = get_db()
    cur = conn.cursor()
    now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    cur.execute(
        "INSERT INTO historico_eventos (candidatura_id, data_evento, tipo_evento, descricao) VALUES (?, ?, ?, ?)",
        (cand_id, now_str, payload.tipo_evento, payload.descricao),
    )
    conn.commit()
    conn.close()
    return {"status": "ok"}


@app.get("/api/files/pdf/{filename}")
def get_pdf(filename: str):
    safe_name = Path(filename).name
    file_path = PRONTOS_DIR / safe_name
    if not file_path.exists():
        raise HTTPException(status_code=404, detail=f"Arquivo PDF não encontrado: {safe_name}")
    return FileResponse(str(file_path), media_type="application/pdf", content_disposition_type="inline")


@app.get("/api/files/doc/{cand_id}/{doc_type}")
def get_markdown_doc(cand_id: int, doc_type: str):
    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT pasta_output, empresa, cargo, item_numero FROM candidaturas WHERE id = ?", (cand_id,))
    row = cur.fetchone()
    conn.close()
    if not row or not row["pasta_output"]:
        raise HTTPException(status_code=404, detail="Pasta de documentos não encontrada para esta vaga")

    doc_map = {
        "interview_prep": "interview_prep.md",
        "rating_report": "rating_report.md",
        "coverage_review": "coverage_review.md",
    }
    fname = doc_map.get(doc_type)
    if not fname:
        raise HTTPException(status_code=400, detail="Tipo de documento inválido")

    fpath = OUTPUTS_DIR / row["pasta_output"] / fname
    if not fpath.exists():
        raise HTTPException(status_code=404, detail=f"Arquivo {fname} não encontrado")

    return {
        "empresa": row["empresa"],
        "cargo": row["cargo"],
        "item_numero": row["item_numero"],
        "doc_type": doc_type,
        "content": fpath.read_text(encoding="utf-8"),
    }


def _strip_accents(text: str) -> str:
    nfkd = unicodedata.normalize("NFKD", text or "")
    return "".join(ch for ch in nfkd if not unicodedata.combining(ch)).lower()


def _decode_mime_header(value: Optional[str]) -> str:
    if not value:
        return ""
    out = []
    for part, enc in decode_header(value):
        if isinstance(part, bytes):
            out.append(part.decode(enc or "utf-8", errors="replace"))
        else:
            out.append(str(part))
    return "".join(out)


def _extract_email_body(msg: email.message.Message) -> str:
    plain_parts, html_parts = [], []
    parts = msg.walk() if msg.is_multipart() else [msg]
    for part in parts:
        ctype = part.get_content_type()
        if "attachment" in str(part.get("Content-Disposition") or ""):
            continue
        payload = part.get_payload(decode=True)
        if not payload:
            continue
        charset = part.get_content_charset() or "utf-8"
        decoded = payload.decode(charset, errors="replace")
        if ctype == "text/plain":
            plain_parts.append(decoded)
        elif ctype == "text/html":
            cleaned = re.sub(r"<(style|script)[^>]*>.*?</\1>", " ", decoded, flags=re.DOTALL | re.IGNORECASE)
            cleaned = re.sub(r"<[^>]+>", " ", cleaned)
            html_parts.append(html_lib.unescape(cleaned))
    text = "\n".join(plain_parts).strip()
    if len(text) < 40 and html_parts:
        text = "\n".join(html_parts).strip()
    return re.sub(r"\s+", " ", text)[:4000]


def _extract_cargo_tags(cargo_norm: str) -> list[str]:
    return [t.strip() for t in re.findall(r"\[([^\]]+)\]", cargo_norm or "") if t.strip()]


def _match_candidatura(
    cand: dict,
    hay_header_norm: str,
    hay_full_norm: str = "",
    sibling_tags: Optional[set[str]] = None,
) -> bool:
    emp_norm = _strip_accents(cand.get("empresa") or "")
    cargo_norm = _strip_accents(cand.get("cargo") or "")
    base_name = re.split(r"[(/&]", emp_norm)[0].strip()
    tokens = base_name.split()
    first_word = tokens[0] if tokens else ""
    if len(first_word) < 3:
        return False

    if len(first_word) < 4 and len(tokens) >= 2:
        two_words = f"{tokens[0]} {tokens[1]}"
        joined = f"{tokens[0]}{tokens[1]}"
        matched = bool(re.search(rf"\b{re.escape(two_words)}\b|\b{re.escape(joined)}\b", hay_header_norm))
    else:
        matched = bool(re.search(rf"\b{re.escape(first_word)}\b", hay_header_norm))
    if not matched:
        return False

    # Evitar colisão entre múltiplas vagas na mesma empresa com tags entre colchetes no cargo
    disambig_text = hay_full_norm or hay_header_norm
    cargo_tags = _extract_cargo_tags(cargo_norm)
    if cargo_tags:
        return all(tag in disambig_text for tag in cargo_tags)
    if sibling_tags:
        other_tags = sibling_tags - set(cargo_tags)
        if any(tag in disambig_text for tag in other_tags):
            return False
    return True


def _classify_email_feedback(subj_norm: str, body_norm: str, current_stage: str) -> Optional[dict]:
    text = f"{subj_norm} {body_norm}"
    rejection_markers = (
        "nao seguiremos",
        "nao seguira",
        "optamos por seguir com outro",
        "optamos por seguir com outros",
        "decidimos seguir por outro caminho",
        "optamos por nao avancar",
        "vaga congelada",
        "foi congelada",
        "posicao ja foi preenchida",
        "posicao foi preenchida",
        "processo foi encerrado",
        "processo seletivo foi finalizado",
        "nao esta alinhado",
        "nao esta alinhada",
        "nao e a melhor para o seu momento",
        "finalizamos essa vaga",
        "nao levar sua candidatura adiante",
    )
    if any(m in text for m in rejection_markers):
        if current_stage == "Encerrada":
            return None
        salary_mismatch = any(k in text for k in ("faixa salarial", "expectativa salarial", "expectativa de faixa"))
        motivo = "Recusado pela Empresa (Faixa Salarial)" if salary_mismatch else "Recusado pela Empresa"
        return {"status_andamento": "Encerrada", "motivo_encerramento": motivo, "respondeu": 1}

    interview_markers = (
        "pre-entrevista",
        "convite para entrevista",
        "teams.microsoft.com/l/meetup-join",
        "agendar entrevista",
        "agendar conversa",
        "digai",
        "entrevista",
    )
    if any(m in text for m in interview_markers) and current_stage != "Encerrada":
        is_ai = any(k in text for k in ("assistente de ia", "pre-entrevista com a re", "digai", "entrevista digital", "robo", "bot"))
        tipo_ent = "IA (Entrevista Automatizada / Bot)" if is_ai else "Pessoa (RH / Recrutador)"
        return {"status_andamento": "Entrevista", "tipo_entrevista": tipo_ent, "respondeu": 1}

    test_markers = (
        "teste comportamental",
        "avaliacao de personalidade",
        "mapeamento cultural",
        "complete sua inscricao",
        "complete sua candidatura",
        "questionario",
        "case tecnico",
        "desafio tecnico",
    )
    if any(m in text for m in test_markers) and current_stage in ("A enviar", "Enviada", "Em conversa"):
        return {"status_andamento": "Teste / Case", "respondeu": 1}

    confirmation_markers = (
        "candidatura confirmada",
        "candidatura foi enviada",
        "recebemos sua inscricao",
        "recebemos sua candidatura",
        "obrigado por se candidatar",
        "obrigada por se candidatar",
        "inscricao foi confirmada",
    )
    if any(m in text for m in confirmation_markers) and current_stage == "A enviar":
        return {"status_andamento": "Enviada", "respondeu": 0}

    return None


@app.post("/api/sync-gmail")
def sync_gmail():
    env_path = PRIVADO_DIR / ".env"
    creds = _read_env_file(env_path)
    if not creds:
        creds = _read_env_file(BASE_DIR / ".env")

    user = creds.get("GMAIL_USER") or CANDIDATE_EMAIL
    pwd = creds.get("GMAIL_APP_PASSWORD", "")
    if not user or not pwd:
        raise HTTPException(status_code=400, detail="GMAIL_USER e GMAIL_APP_PASSWORD devem estar configurados no .env")

    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT * FROM candidaturas")
    cands = [dict(r) for r in cur.fetchall()]

    tags_by_company: dict[str, set[str]] = {}
    for c in cands:
        emp_key = _strip_accents(re.split(r"[(/&]", c.get("empresa") or "")[0].strip())
        tags_by_company.setdefault(emp_key, set()).update(_extract_cargo_tags(_strip_accents(c.get("cargo") or "")))

    mail = imaplib.IMAP4_SSL("imap.gmail.com", 993)
    mail.login(user, pwd)
    mail.select("INBOX", readonly=True)
    _, data = mail.search(None, "ALL")
    ids = data[0].split()[-150:]  # ordem cronológica (mais antigos -> mais recentes)

    noise_markers = (
        "notifications@github.com",
        "jobalerts-noreply@linkedin.com",
        "newsletters-noreply@linkedin.com",
        "novas vagas semelhantes",
    )

    matched_count = 0
    updated_count = 0
    now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    for i in range(0, len(ids), 50):
        batch = b",".join(ids[i : i + 50])
        _, msg_data = mail.fetch(batch, "(BODY.PEEK[])")
        for rp in msg_data:
            if not isinstance(rp, tuple):
                continue
            msg = email.message_from_bytes(rp[1])
            subj = _decode_mime_header(msg.get("Subject")).replace("\r", "").replace("\n", " ").strip()
            sender = _decode_mime_header(msg.get("From")).replace("\r", "").replace("\n", " ").strip()
            try:
                dt_obj = parsedate_to_datetime(msg.get("Date"))
                dt_str = dt_obj.strftime("%Y-%m-%d %H:%M")
                date_only = dt_obj.strftime("%Y-%m-%d")
            except Exception:
                dt_str = str(msg.get("Date") or "")
                date_only = datetime.date.today().strftime("%Y-%m-%d")

            hay_header_norm = _strip_accents(f"{subj} {sender}")
            if any(nm in hay_header_norm for nm in noise_markers):
                continue

            body_text = _extract_email_body(msg)
            hay_full_norm = _strip_accents(f"{subj} {sender} {body_text}")
            subj_norm = _strip_accents(subj)
            body_norm = _strip_accents(body_text)

            for c in cands:
                emp_key = _strip_accents(re.split(r"[(/&]", c.get("empresa") or "")[0].strip())
                if not _match_candidatura(c, hay_header_norm, hay_full_norm, tags_by_company.get(emp_key)):
                    continue
                desc_ev = f"E-mail recebido ({dt_str}): {subj}"
                cur.execute(
                    "SELECT id FROM historico_eventos WHERE candidatura_id = ? AND (descricao = ? OR descricao LIKE ?)",
                    (c["id"], desc_ev, f"%{subj}%"),
                )
                if cur.fetchone():
                    continue

                cur.execute(
                    "INSERT INTO historico_eventos (candidatura_id, data_evento, tipo_evento, descricao) VALUES (?, ?, 'EMAIL', ?)",
                    (c["id"], dt_str, desc_ev),
                )
                matched_count += 1

                decision = _classify_email_feedback(subj_norm, body_norm, c.get("status_andamento") or "A enviar")
                if not decision:
                    continue

                old_stage = c.get("status_andamento") or "A enviar"
                new_stage = decision["status_andamento"]
                updates = dict(decision)
                updates = derive_flags(new_stage, c, updates)
                if new_stage == "Enviada" and not c.get("data_candidatura"):
                    updates["data_candidatura"] = date_only
                if updates.get("respondeu") == 1:
                    updates["canal_resposta"] = "E-mail"
                    if not c.get("data_resposta"):
                        updates["data_resposta"] = date_only
                if new_stage == "Encerrada" and not c.get("data_encerramento"):
                    updates["data_encerramento"] = date_only
                if new_stage == "Entrevista" and not c.get("data_entrevista"):
                    updates["data_entrevista"] = date_only
                    updates["num_entrevistas"] = max(1, int(c.get("num_entrevistas") or 0))
                updates["updated_at"] = now_str

                set_clause = ", ".join(f"{k} = ?" for k in updates.keys())
                cur.execute(
                    f"UPDATE candidaturas SET {set_clause} WHERE id = ?",
                    list(updates.values()) + [c["id"]],
                )
                if new_stage != old_stage:
                    motivo_txt = f" ({updates['motivo_encerramento']})" if updates.get("motivo_encerramento") else ""
                    cur.execute(
                        "INSERT INTO historico_eventos (candidatura_id, data_evento, tipo_evento, descricao) VALUES (?, ?, 'ESTAGIO', ?)",
                        (c["id"], now_str, f"Estágio alterado de '{old_stage}' para '{new_stage}'{motivo_txt} via Gmail."),
                    )
                    updated_count += 1
                c.update(updates)

    mail.logout()
    conn.commit()
    conn.close()
    return {"status": "ok", "matched_emails": matched_count, "updated_stages": updated_count}


if __name__ == "__main__":
    import uvicorn

    init_db()
    uvicorn.run(app, host="127.0.0.1", port=8765)

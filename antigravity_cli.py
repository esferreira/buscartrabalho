#!/usr/bin/env python3
"""
antigravity_cli.py — Adaptador local do projeto 'meu-emprego-novo' para execução
100% dentro do Antigravity sem necessidade de CrewAI ou chaves de API externas.

Comandos disponíveis:
  1. extract-inputs : Extrai texto de PDFs/DOCXs + profile_truth.md + about_me.md em input/<person>/
                      e gera o prompt/contexto pronto para o Antigravity criar data/<person>/resume.json.
  2. prepare-job    : Prepara a pasta outputs/<person>/<role>/, identifica o cargo, busca o currículo
                      mais aderente já gerado e gera os prompts iniciais dos agentes.
  3. render         : Valida o JSON, gera o LaTeX e compila o PDF (via pdflatex ou reportlab),
                      informando a contagem de páginas.
  4. snapshot       : Salva ou restaura o snapshot de melhor nota durante o ciclo de revisão (Hiring Manager ⇄ Editor).
  5. compare        : Gera um PDF de comparação (diff colorido) entre o currículo original e o gerado.
  6. status         : Lista pessoas configuradas em input/ e data/, perfis e currículos já gerados em outputs/.
  7. quarantine     : Lista empresas em quarentena por devolutiva negativa nos últimos N dias.
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

# Configura UTF-8 no console Windows
for stream in (sys.stdout, sys.stderr):
    if hasattr(stream, "reconfigure"):
        stream.reconfigure(encoding="utf-8", errors="replace")

ROOT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT_DIR))

from prompts.job_application_prompts import (
    JSON_STRUCTURE,
    get_applicant_prompt,
    get_editor_prompt,
    get_hr_prompt,
    get_interview_coach_prompt,
    get_strategist_prompt,
)
from resume.generator import generate
from src.agents.refinement import parse_rating
from src.scripts.quarantine import collect_quarantine, validate_search_markdown
from src.scripts.resume_matcher import extract_job_title, find_best_resume
from tools.tools_utils import count_pages_and_lines, generate_comparison_pdf


def _extract_pdf(path: Path) -> str:
    import fitz  # PyMuPDF
    doc = fitz.open(str(path))
    return "\n".join(page.get_text() for page in doc)


def _extract_docx(path: Path) -> str:
    from docx import Document
    doc = Document(str(path))
    return "\n".join(p.text for p in doc.paragraphs if p.text.strip())


def _is_legacy_doc(path: Path) -> bool:
    with open(path, "rb") as f:
        return f.read(8) == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"


def _extract_file(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix == ".pdf":
        return _extract_pdf(path)
    elif suffix == ".doc" and _is_legacy_doc(path):
        try:
            res = subprocess.run(["antiword", str(path)], capture_output=True, check=True)
            return res.stdout.decode("cp1252", errors="replace")
        except Exception as exc:
            print(f"[AVISO] Não foi possível extrair {path.name} via antiword: {exc}")
            return ""
    elif suffix in (".docx", ".doc"):
        return _extract_docx(path)
    return ""


def _load_source_context(person: str) -> str:
    context = ""
    for filename in ("profile_truth.md", "about_me.md"):
        source = ROOT_DIR / "input" / person / filename
        if source.exists():
            context += f"\n### {filename}\n{source.read_text(encoding='utf-8')}\n"
    return (
        "\nSOURCE RULES: profile_truth.md corrections and exclusions override the base JSON "
        "and about_me.md. Use about_me.md only for complementary professional evidence. "
        "Ignore placeholders and unconfirmed credentials. Preserve expired certification "
        "status and education in progress. ALWAYS include every academic degree from profile_truth.md "
        "in the education section; never omit or shorten the education list. Never include family health "
        "or private personal context in the resume. Do not attribute general skills to specific employers "
        "without evidence. These documents supplement the Original Resume as factual sources.\n"
        + context
    )


def cmd_extract_inputs(args):
    person = args.person
    input_dir = ROOT_DIR / "input" / person
    if not input_dir.exists():
        print(f"[ERRO] Diretório '{input_dir}' não encontrado. Crie-o e adicione seus currículos/profile_truth.md.")
        sys.exit(1)

    supported = {".pdf", ".docx", ".doc"}
    texts = {}
    for f in sorted(input_dir.iterdir()):
        if f.is_file() and f.suffix.lower() in supported:
            text = _extract_file(f)
            if text.strip():
                texts[f.name] = text
                print(f"  ✓ Extraído: {f.name} ({len(text)} caracteres)")

    truth_path = input_dir / "profile_truth.md"
    truth_text = truth_path.read_text(encoding="utf-8") if truth_path.exists() else ""
    if truth_text:
        print(f"  ✓ Carregado: profile_truth.md ({len(truth_text)} caracteres)")

    about_path = input_dir / "about_me.md"
    about_text = about_path.read_text(encoding="utf-8") if about_path.exists() else ""
    if about_text:
        print(f"  ✓ Carregado: about_me.md ({len(about_text)} caracteres)")

    if not texts and not truth_text:
        print(f"[ERRO] Nenhum arquivo PDF/DOCX ou profile_truth.md encontrado em {input_dir}")
        sys.exit(1)

    data_dir = ROOT_DIR / "data" / person
    data_dir.mkdir(parents=True, exist_ok=True)
    extracted_file = data_dir / "_extracted_inputs.md"

    parts = [
        f"# Dados Extraídos para `{person}`",
        "",
        "## Schema JSON Obrigatório (`data/<person>/resume.json`)",
        "```json",
        JSON_STRUCTURE.strip(),
        "```",
    ]
    if truth_text:
        parts.extend([
            "",
            "## Fonte de Verdade Absoluta (`profile_truth.md`)",
            truth_text,
        ])
    if about_text:
        parts.extend([
            "",
            "## Contexto Complementar (`about_me.md`)",
            about_text,
        ])
    for name, content in texts.items():
        parts.extend([
            "",
            f"## Currículo Extraído: `{name}`",
            "```text",
            content.strip(),
            "```",
        ])

    extracted_file.write_text("\n".join(parts), encoding="utf-8")
    print(f"\n✓ Insumos consolidados salvos em: {extracted_file}")
    print(f"  Próximo passo do Antigravity: ler '{extracted_file}' e salvar o JSON estruturado em 'data/{person}/resume.json'.")


def cmd_prepare_job(args):
    person = args.person
    lang = args.lang
    original_resume_path = ROOT_DIR / "data" / person / "resume.json"

    if not original_resume_path.exists():
        print(f"[ERRO] Currículo base não encontrado em: {original_resume_path}")
        print(f"Execute primeiro: python antigravity_cli.py extract-inputs --person {person}")
        sys.exit(1)

    if args.role:
        job_path = ROOT_DIR / "data" / person / "job_profiles" / f"{args.role}.txt"
        if not job_path.exists():
            print(f"[ERRO] Perfil de vaga não encontrado: {job_path}")
            sys.exit(1)
        job_desc = job_path.read_text(encoding="utf-8")
        role_name = args.role
        base_resume_path = original_resume_path
    else:
        job_path = Path(args.job) if args.job else (ROOT_DIR / "input" / person / "job_desc.md")
        if not job_path.is_absolute():
            job_path = ROOT_DIR / job_path
        if not job_path.exists():
            print(f"[ERRO] Arquivo de vaga não encontrado: {job_path}")
            sys.exit(1)
        job_desc = job_path.read_text(encoding="utf-8")
        role_name = args.slug or extract_job_title(job_desc)

        match = find_best_resume(
            job_desc,
            outputs_dir=str(ROOT_DIR / "outputs" / person),
            exclude_folder=role_name,
        )
        truth_path = ROOT_DIR / "input" / person / "profile_truth.md"
        latest_source_mtime = max(
            original_resume_path.stat().st_mtime,
            truth_path.stat().st_mtime if truth_path.exists() else 0.0,
        )
        if match and Path(match[0]).stat().st_mtime >= latest_source_mtime:
            match_path, match_score, match_folder = match
            base_resume_path = Path(match_path)
            print(f"[INFO] Currículo mais aderente encontrado: outputs/{person}/{match_folder}/ ({match_score:.0%})")
        else:
            base_resume_path = original_resume_path
            if match:
                print("[INFO] Ignorando currículo antigo em outputs/ (anterior à última atualização de profile_truth.md / resume.json). Usando currículo base atualizado.")
            else:
                print("[INFO] Usando currículo base original (data/<person>/resume.json).")

    output_dir = ROOT_DIR / "outputs" / person / role_name
    for subdir in ("json", "latex", "pdf", "_snapshots"):
        (output_dir / subdir).mkdir(parents=True, exist_ok=True)

    dst_json = output_dir / "json" / "resume.json"
    if base_resume_path.resolve() == dst_json.resolve():
        base_resume_path = original_resume_path
    shutil.copy(base_resume_path, dst_json)

    original_resume = json.loads(original_resume_path.read_text(encoding="utf-8"))
    source_context = _load_source_context(person)

    # Salva metadados e o prompt do Agente 1 (Career Strategist) para o Antigravity usar diretamente
    meta = {
        "person": person,
        "role": role_name,
        "language": lang,
        "job_profile_path": str(job_path),
        "original_resume_path": str(original_resume_path),
        "base_resume_used": str(base_resume_path),
        "output_dir": str(output_dir),
        "target_rating": 8.5,
        "max_revisions": 3,
        "evaluations": [],
    }
    (output_dir / "_antigravity_state.json").write_text(
        json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8"
    )

    strategist_prompt = get_strategist_prompt(job_desc, original_resume, lang) + source_context
    (output_dir / "_prompt_1_strategist.md").write_text(strategist_prompt, encoding="utf-8")

    print(f"\n✓ Ambiente da vaga preparado com sucesso!")
    print(f"  Pessoa           : {person}")
    print(f"  Cargo/Pasta      : {role_name}")
    print(f"  Idioma           : {lang}")
    print(f"  Diretório saída  : {output_dir}")
    print(f"  JSON de trabalho : {dst_json}")
    print(f"  Prompt Agente 1  : {output_dir / '_prompt_1_strategist.md'}")


def cmd_build_prompts(args):
    """Atualiza os prompts de Avaliação (Hiring Manager), Edição (Editor) e Finais com base no JSON atual."""
    output_dir = Path(args.output_dir)
    if not output_dir.is_absolute():
        output_dir = ROOT_DIR / output_dir

    state_file = output_dir / "_antigravity_state.json"
    if not state_file.exists():
        print(f"[ERRO] Estado não encontrado em {state_file}. Rode 'prepare-job' primeiro.")
        sys.exit(1)

    state = json.loads(state_file.read_text(encoding="utf-8"))
    person = state["person"]
    lang = state["language"]
    job_desc = Path(state["job_profile_path"]).read_text(encoding="utf-8")
    original_resume = json.loads(Path(state["original_resume_path"]).read_text(encoding="utf-8"))
    current_resume = json.loads((output_dir / "json" / "resume.json").read_text(encoding="utf-8"))
    source_context = _load_source_context(person)

    hr_prompt = (
        get_hr_prompt(job_desc, current_resume)
        + source_context
        + "\nAudit coverage per position against all sources; do not recommend cuts for page count."
    )
    (output_dir / "_prompt_2_hiring_manager.md").write_text(hr_prompt, encoding="utf-8")

    editor_prompt = (
        get_editor_prompt(job_desc, current_resume, original_resume, lang)
        + source_context
    )
    (output_dir / "_prompt_3_editor.md").write_text(editor_prompt, encoding="utf-8")

    coach_prompt = get_interview_coach_prompt(job_desc, current_resume, lang) + source_context
    (output_dir / "_prompt_5_interview_coach.md").write_text(coach_prompt, encoding="utf-8")

    print(f"✓ Prompts atualizados em {output_dir}:")
    print(f"  - _prompt_2_hiring_manager.md")
    print(f"  - _prompt_3_editor.md")
    print(f"  - _prompt_5_interview_coach.md")


def cmd_record_eval(args):
    """Registra uma nota do Hiring Manager e faz snapshot se for a maior nota até agora (mesma lógica de refinement.py)."""
    output_dir = Path(args.output_dir)
    if not output_dir.is_absolute():
        output_dir = ROOT_DIR / output_dir

    state_file = output_dir / "_antigravity_state.json"
    state = json.loads(state_file.read_text(encoding="utf-8"))

    feedback_text = ""
    if args.feedback_file:
        fb_path = Path(args.feedback_file)
        if not fb_path.is_absolute():
            fb_path = ROOT_DIR / fb_path
        feedback_text = fb_path.read_text(encoding="utf-8")
    rating = args.rating if args.rating is not None else parse_rating(feedback_text)

    if rating is None:
        print("[ERRO] Não foi possível extrair a nota (FINAL_RATING: X.X). Informe --rating ou inclua FINAL_RATING no arquivo.")
        sys.exit(1)

    evals = state.get("evaluations", [])
    best_prev = max((e["rating"] for e in evals), default=None)
    improved = best_prev is None or rating > best_prev

    idx = len(evals) + 1
    snap_json = output_dir / "_snapshots" / f"resume_eval_{idx}_{rating}.json"
    shutil.copy(output_dir / "json" / "resume.json", snap_json)

    if improved:
        best_json = output_dir / "_snapshots" / "best_resume.json"
        shutil.copy(output_dir / "json" / "resume.json", best_json)
        if (output_dir / "coverage_review.md").exists():
            shutil.copy(output_dir / "coverage_review.md", output_dir / "_snapshots" / "best_coverage_review.md")
        state["best_rating"] = rating
        state["best_feedback"] = feedback_text

    evals.append({"round": idx, "rating": rating, "improved": improved})
    state["evaluations"] = evals

    target = state.get("target_rating", 8.5)
    max_rev = state.get("max_revisions", 3)
    revisions_done = idx - 1

    if rating >= target:
        action = "STOP_TARGET_REACHED"
        reason = f"Meta atingida ({rating} >= {target})."
    elif not improved:
        action = "STOP_NO_IMPROVEMENT"
        reason = f"A última revisão ({rating}) não superou a melhor nota ({best_prev}). Restaurando melhor versão."
        shutil.copy(output_dir / "_snapshots" / "best_resume.json", output_dir / "json" / "resume.json")
        if (output_dir / "_snapshots" / "best_coverage_review.md").exists():
            shutil.copy(output_dir / "_snapshots" / "best_coverage_review.md", output_dir / "coverage_review.md")
    elif revisions_done >= max_rev:
        action = "STOP_MAX_REVISIONS"
        reason = f"Limite de {max_rev} revisões atingido."
    else:
        action = "CONTINUE_REVISE"
        reason = f"Nota {rating} < {target} (revisão {revisions_done}/{max_rev}). Pode executar mais uma rodada do Editor."

    state["last_action"] = action
    state["stop_reason"] = reason
    state_file.write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")

    print(f"✓ Avaliação #{idx} registrada: Nota = {rating} (Melhor = {state.get('best_rating')})")
    print(f"  Decisão: {action} — {reason}")


def cmd_render(args):
    output_dir = Path(args.output_dir)
    if not output_dir.is_absolute():
        output_dir = ROOT_DIR / output_dir

    json_path = output_dir / "json" / "resume.json"
    latex_path = output_dir / "latex" / "output_resume.tex"
    pdf_dir = output_dir / "pdf"

    if not json_path.exists():
        print(f"[ERRO] Arquivo JSON não encontrado: {json_path}")
        sys.exit(1)

    # Validação estrutural rápida
    sys.path.insert(0, str(ROOT_DIR / "meu-emprego-novo-pipeline" / "scripts"))
    from validar_json import validar
    dados = json.loads(json_path.read_text(encoding="utf-8"))
    erros, avisos = validar(dados)
    for a in avisos:
        print(f"  [AVISO] {a}")
    if erros:
        for e in erros:
            print(f"  [ERRO VALIDAÇÃO] {e}")
        if not args.force:
            print("[ERRO] Corrija os erros do resume.json antes de renderizar (ou use --force).")
            sys.exit(1)

    state_file = output_dir / "_antigravity_state.json"
    lang = args.lang
    if not lang and state_file.exists():
        lang = json.loads(state_file.read_text(encoding="utf-8")).get("language", "pt-BR")
    os.environ["RESUME_LANGUAGE"] = lang or "pt-BR"
    os.environ["RESUME_OUTPUT_DIR"] = str(output_dir)

    latex_path.parent.mkdir(parents=True, exist_ok=True)
    pdf_dir.mkdir(parents=True, exist_ok=True)

    generate(json_path=str(json_path), latex_path=str(latex_path), pdf_dir=str(pdf_dir))
    pdf_path = pdf_dir / "output_resume.pdf"

    if pdf_path.exists():
        if getattr(args, "pdf_name", None):
            custom_name = args.pdf_name if args.pdf_name.endswith(".pdf") else f"{args.pdf_name}.pdf"
            custom_pdf_path = pdf_dir / custom_name
            shutil.copy(pdf_path, custom_pdf_path)
            prontos_dir = output_dir.parent / "prontos_para_envio"
            prontos_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy(pdf_path, prontos_dir / custom_name)
            print(f"  PDF Nomeado : {custom_pdf_path}")
            print(f"  Cópia Pronta: {prontos_dir / custom_name}")
        try:
            pages, lines = count_pages_and_lines(str(pdf_path))
            print(f"\n✓ Currículo renderizado com sucesso!")
            print(f"  LaTeX : {latex_path}")
            print(f"  PDF   : {pdf_path}")
            print(f"  Páginas: {pages} (linhas na última página: {lines})")
        except Exception as exc:
            print(f"\n✓ PDF gerado em: {pdf_path} (contagem de páginas indisponível: {exc})")
    else:
        print("[ERRO] Falha ao gerar o PDF.")
        sys.exit(1)


def cmd_compare(args):
    orig = Path(args.original)
    gen = Path(args.generated)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    generate_comparison_pdf(str(orig), str(gen), str(out))
    print(f"✓ PDF de comparação salvo em: {out}")


def cmd_status(args):
    print("=== Status do Projeto Meu Emprego Novo (Modo Antigravity) ===")
    for folder_label, rel in [("Inputs (input/)", "input"), ("Dados Base (data/)", "data"), ("Saídas (outputs/)", "outputs")]:
        base = ROOT_DIR / rel
        print(f"\n[{folder_label}]")
        if not base.exists():
            print("  (pasta ainda não criada)")
            continue
        subdirs = sorted(d for d in base.iterdir() if d.is_dir())
        if not subdirs:
            print("  (vazio)")
        for d in subdirs:
            files = [f.name for f in d.iterdir() if f.is_file()]
            sub_items = [sd.name for sd in d.iterdir() if sd.is_dir()]
            print(f"  - {d.name}/ -> arquivos: {files or 'nenhum'} | subpastas: {sub_items or 'nenhuma'}")


def cmd_quarantine(args):
    privado_dir = ROOT_DIR / "meu-emprego-novo-pipeline" / "privado"
    items = collect_quarantine(privado_dir, days=args.days)

    validation = None
    if args.validate_search:
        validation = validate_search_markdown(Path(args.validate_search), privado_dir, days=args.days)

    if args.json:
        payload = {"days": args.days, "count": len(items), "companies": items}
        if validation is not None:
            payload["validation"] = validation
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        if validation is not None and not validation["ok"]:
            sys.exit(1)
        return

    print(f"=== Quarentena de {args.days} Dias (Empresas bloqueadas para novas buscas) ===")
    if not items:
        print("Nenhuma empresa em quarentena no período.")
    else:
        for it in items:
            print(
                f"- {it['empresa']} | Negativa: {it['data_negativa']} | "
                f"Libera em: {it['libera_em']} (faltam {it['dias_restantes']}d) | "
                f"{it['cargo']} [{it['origem']}]"
            )
        print(f"\nTotal bloqueadas: {len(items)} empresa(s).")

    if validation is not None:
        print(f"\n=== Validação da Busca ({args.validate_search}) ===")
        print(f"Vagas verificadas: {validation['checked_count']}")
        if validation["ok"]:
            print("✓ Todas as vagas possuem link individual válido e 0 conflitos com a quarentena.")
        else:
            print("✗ Falhas encontradas na validação:")
            for err in validation["errors"]:
                print(f"  - {err}")
            sys.exit(1)


def main():
    parser = argparse.ArgumentParser(
        description="Adaptador CLI do Meu Emprego Novo para execução nativa no Antigravity (sem API keys)"
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_ext = sub.add_parser("extract-inputs", help="Extrai texto de PDFs/DOCXs e profile_truth.md em input/<person>/")
    p_ext.add_argument("--person", required=True, help="Identificador da pessoa (ex: dev_procurando, meu_perfil)")
    p_ext.set_defaults(func=cmd_extract_inputs)

    p_prep = sub.add_parser("prepare-job", help="Prepara diretório de saída e contexto para uma vaga ou perfil")
    p_prep.add_argument("--person", required=True, help="Identificador da pessoa")
    p_prep.add_argument("--job", default=None, help="Caminho para o arquivo de descrição da vaga (padrão: input/<person>/job_desc.md)")
    p_prep.add_argument("--role", default=None, help="Nome do perfil em data/<person>/job_profiles/<role>.txt")
    p_prep.add_argument("--slug", default=None, help="Nome exato da subpasta em outputs/<person>/<slug>")
    p_prep.add_argument("--lang", default="pt-BR", help="Idioma do currículo: pt-BR (padrão) ou en")
    p_prep.set_defaults(func=cmd_prepare_job)

    p_prompts = sub.add_parser("build-prompts", help="Gera/atualiza prompts de avaliação, edição e entrevista para o output_dir")
    p_prompts.add_argument("--output-dir", required=True, help="Caminho de outputs/<person>/<role>")
    p_prompts.set_defaults(func=cmd_build_prompts)

    p_eval = sub.add_parser("record-eval", help="Registra nota do Hiring Manager e controla snapshots da melhor versão")
    p_eval.add_argument("--output-dir", required=True, help="Caminho de outputs/<person>/<role>")
    p_eval.add_argument("--rating", type=float, default=None, help="Nota numérica (1 a 10)")
    p_eval.add_argument("--feedback-file", default=None, help="Arquivo markdown com o parecer do Hiring Manager")
    p_eval.set_defaults(func=cmd_record_eval)

    p_ren = sub.add_parser("render", help="Valida o resume.json e gera o LaTeX e o PDF final")
    p_ren.add_argument("--output-dir", required=True, help="Caminho de outputs/<person>/<role>")
    p_ren.add_argument("--pdf-name", default=None, help="Nome personalizado do arquivo PDF gerado (ex: Curriculo_Candidato_Item_4.pdf)")
    p_ren.add_argument("--lang", default=None, help="Idioma (pt-BR ou en)")
    p_ren.add_argument("--force", action="store_true", help="Gera o PDF mesmo se houver avisos/erros de validação")
    p_ren.set_defaults(func=cmd_render)

    p_cmp = sub.add_parser("compare", help="Gera PDF comparativo (diff colorido) entre dois PDFs")
    p_cmp.add_argument("--original", required=True, help="Caminho do PDF original")
    p_cmp.add_argument("--generated", required=True, help="Caminho do PDF gerado")
    p_cmp.add_argument("--out", default="outputs/pdf/compare_diff.pdf", help="Caminho do PDF de saída")
    p_cmp.set_defaults(func=cmd_compare)

    p_st = sub.add_parser("status", help="Exibe o status das pastas input/, data/ e outputs/")
    p_st.set_defaults(func=cmd_status)

    p_q = sub.add_parser("quarantine", help="Lista empresas em quarentena pós-negativa recente")
    p_q.add_argument("--days", type=int, default=30, help="Janela de quarentena em dias (padrão: 30)")
    p_q.add_argument("--validate-search", default=None, help="Valida um arquivo busca.md contra quarentena e links individuais")
    p_q.add_argument("--json", action="store_true", help="Imprime saída em JSON")
    p_q.set_defaults(func=cmd_quarantine)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()


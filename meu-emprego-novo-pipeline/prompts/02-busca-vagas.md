# Prompt: busca de vagas

Adapte os campos entre `[colchetes]`.

```
Busque vagas no [LinkedIn / Indeed / site X] com estes critérios:
- Cargos: [lista]
- Modalidade: [remoto / híbrido / presencial em CIDADE]
- Local: [Brasil / LATAM / mundo]
- Publicadas desde: [AAAA-MM-DD]

Antes de buscar, leia vagas_excluidas.md, tracker.csv/candidaturas.db e execute `python antigravity_cli.py quarantine --days 30`.
Regra obrigatória — Quarentena de 30 Dias Pós-Negativa:
- NUNCA inclua na lista nenhuma vaga de empresas que enviaram devolutiva negativa (`Recusado pela Empresa`, `Processo Encerrado` ou `Vaga Congelada`) nos últimos 30 dias corridos.
- Uma empresa bloqueada só volta a ser elegível para novas buscas a partir do 31º dia após a data da negativa (`data_negativa + 30 dias`).
- Também não repita empresas presentes em vagas_excluidas.md ou com candidatura ativa em andamento.
Regra obrigatória — Link Individual da Vaga (INEGOCIÁVEL):
- O resultado final da busca SÓ pode conter vagas que possuam o **link individual e direto da vaga aberta** (ex.: `.../vagas/<uuid>/<slug>`, `.../jobs/<id>`, `.../vaga/<id>`, `.../job/<codigo>`, `.../job_posting/<slug>`, `.../vacancy/<id>`).
- É terminantemente PROIBIDO listar no resultado final links genéricos de portais de carreiras (ex.: `https://empresa.gupy.io/`, `https://empresa.inhire.app/vagas`, `https://boards.greenhouse.io/empresa`).
- Empresas cujo link individual não for localizado ou cuja vaga estiver encerrada devem ficar apenas na seção final de descartes.
Use profile_truth.md para descartar vagas claramente incompatíveis.

Formato da resposta:
1. Dois grupos: "Candidatura simplificada" e "Candidatura externa".
2. Numeração contínua entre os grupos.
3. Para cada vaga: título | empresa | local/modalidade | data de publicação | link.
4. Abaixo, em 1 ou 2 linhas, os requisitos principais.
5. No fim, liste o que você descartou e por quê.

Não se candidate a nada. Não use dados de documentos.
```

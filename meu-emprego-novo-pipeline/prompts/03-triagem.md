# Prompt: triagem de vagas

```
Avalie as vagas da lista abaixo contra profile_truth.md.

Para cada vaga, devolva uma linha de tabela com:
número | título/empresa | aderência (alta/média/baixa) | evidência no perfil (cite o trecho) | lacunas obrigatórias | recomendação (candidatar / decidir / descartar)

Regras:
- Quarentena de 30 Dias Pós-Negativa (INEGOCIÁVEL): antes de triar, confira `python antigravity_cli.py quarantine --days 30` e `vagas_excluidas.md`. Se a empresa deu negativa (`Recusado pela Empresa`, `Processo Encerrado` ou `Vaga Congelada`) nos últimos 30 dias corridos, classifique automaticamente como `descartar` (liberada somente após completar 30 dias da negativa).
- Link Individual Obrigatório: descarte imediatamente qualquer item cujo link aponte para página genérica de carreiras (sem URL individual da vaga aberta).
- Aderência "alta" só se os requisitos obrigatórios tiverem evidência no perfil.
- Se faltar evidência, escreva "sem evidência"; não suponha.
- Marque sinais de golpe (domínio de e-mail estranho, pedido de documento ou pagamento, teste que exige baixar código).
- Respeite vagas_excluidas.md.

Lista:
[cole aqui]
```

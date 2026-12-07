# Cadastros com IA

[![testes](https://github.com/llousss/cadastros-ia/actions/workflows/testes.yml/badge.svg)](https://github.com/llousss/cadastros-ia/actions/workflows/testes.yml)

Lê a foto ou o PDF de uma CNH, de um documento de veículo (CRLV) ou de uma nota fiscal com o Gemini (Vertex AI), confere os números com regras exatas e devolve o cadastro do ERP preenchido para revisão.

> Cópia anonimizada de um sistema em produção numa transportadora: nomes, dados e endereços foram trocados; a lógica
> é a original.

## O problema

Cadastrar um motorista, um veículo, um parceiro ou uma nota fiscal no ERP era digitar, campo a campo, o que estava
no documento. Vários campos não aceitam o texto do documento, e sim um código do sistema (município, tipo de
veículo), que precisava ser procurado à parte. Os documentos chegam como foto de celular, às vezes torta ou cortada,
e um dígito trocado num CPF ou num chassi passava pela digitação e só aparecia como problema muito depois.

## Como funciona

```mermaid
flowchart LR
    U[Envio<br>foto, PDF ou XML] --> IA[Leitura pela IA<br>esquema fixo, temperatura 0]
    U -->|XML da NF-e| C
    IA --> C[Conferência exata<br>dígitos verificadores, formatos,<br>chave da NF pelo código de barras]
    C --> M[Códigos do ERP<br>município pelo CEP e IBGE]
    M --> R[Revisão na tela<br>campos com aviso em vermelho]
    R -->|botão gravar| E[(ERP<br>SQL Server)]
```

- A pessoa escolhe o tipo de cadastro e envia um ou mais arquivos. `ia_extracao.extrair_json` manda os arquivos ao
  Gemini com um `response_schema` (campos fixos, UF e categoria da CNH em lista fechada) e temperatura 0.
- A resposta passa por `normalizacao.py` (datas, RG com dígito X, órgão expedidor, placa, chassi, pesos do CRLV em
  kg, tamanhos das colunas) e por `ia_extracao.validar`, que recalcula os dígitos verificadores de CPF, CNPJ
  (inclusive o alfanumérico), PIS, RENAVAM e chave de acesso e confere placa, chassi, CEP, datas e CNH vencida.
- Na nota fiscal, se vier o XML, os dados saem dele sem chamar a IA. No PDF ou foto do DANFE, `nfe.py` procura a
  chave de acesso no texto do PDF e, se não achar, no código de barras; a chave lida assim corrige chave, CNPJ do
  emitente, série e número que a IA tenha lido errado.
- O município é achado pelo CEP (ViaCEP) e, sem CEP, pelo nome padronizado na lista do IBGE; o código IBGE é
  traduzido para o código de município do ERP. Remetente, destinatário e proprietário são procurados pelo CPF/CNPJ.
- Nada é gravado na extração: a tela mostra os campos, os avisos ao lado de cada um, e o INSERT só roda quando a
  pessoa clica em gravar.

## Decisões técnicas

- **Saída da IA presa a um esquema, com temperatura 0** — o que volta são só os campos pedidos, sem texto livre para
  interpretar; a resposta encaixa direto na tela.
- **A conferência é feita por código, não pela IA** — tudo o que tem dígito verificador é recalculado; o que não
  confere vira aviso ao lado do campo e quem decide é a pessoa. Na nota fiscal, a chave lida do texto do PDF ou do
  código de barras prevalece sobre a leitura da IA.
- **XML antes da IA** — quando o cliente manda o XML da NF-e, a leitura é exata e não tem custo de IA.
- **Cache pelo hash do conteúdo e log de uso** — o mesmo arquivo enviado de novo não gera nova chamada paga; cada
  chamada (ou falha, com o tipo do erro) vira uma linha em `uso_ia.log` com tokens e tempo, para acompanhar custo e
  comparar modelos.
- **Espera limitada** — cada tentativa espera até `GEMINI_TIMEOUT_S` (padrão 60 s) e são no máximo
  `GEMINI_TENTATIVAS` (padrão 2); a mensagem de erro diz o que houve e o que fazer.
- **Uma lógica, dois jeitos de rodar** — `app.py` sobe com Waitress em `0.0.0.0` para a rede local;
  `erp_web_launcher.py` importa o mesmo app para o executável que roda dentro do ERP web (sessão remota): sobe em
  `127.0.0.1` numa porta livre, abre o Edge em modo app e encerra o processo cerca de dois minutos depois do último
  sinal da página (`/heartbeat` a cada 30 s). Corrigir uma regra corrige os dois.

## Stack

- Python, Flask, Waitress
- Google Vertex AI (Gemini) pelo SDK `google-genai`
- `pypdf`, `pypdfium2`, `zxing-cpp` e Pillow (chave da NF-e pelo texto e pelo código de barras)
- SQL Server pelo `pyodbc` (SQL sempre parametrizado)
- ViaCEP e API de localidades do IBGE
- Front em HTML e JavaScript sem framework (um template por sistema)
- PyInstaller (`--onedir`) para o executável do ERP web
- pytest

## Como rodar

São dois sistemas independentes, cada um na sua pasta e com o seu `requirements.txt`: `documentos/` (motorista,
veículo e parceiro) e `nota-fiscal/`.

Para usar de verdade é preciso: um projeto no Google Cloud com Vertex AI e uma service account (o JSON fica fora do
repositório, apontado por `GOOGLE_APPLICATION_CREDENTIALS`), e um SQL Server com as tabelas do ERP. Os nomes de
tabelas e colunas desta cópia são genéricos (`motoristas`, `veiculos`, `parceiros`, `notas_fiscais`, `municipios`...)
e o esquema do ERP não acompanha o repositório, então gravar exige adaptar as consultas a um banco real.

```
cd documentos                       # ou: cd nota-fiscal
python -m venv .venv
.venv\Scripts\activate              # Linux/macOS: source .venv/bin/activate
pip install -r requirements.txt
copy .env.example .env              # Linux/macOS: cp .env.example .env  (troque os valores)
python app.py                       # http://localhost:8080 (documentos) ou :8081 (nota-fiscal), variável PORTA
```

Sem Vertex AI e sem banco, dá para rodar os testes (a IA, o banco, o ViaCEP e o IBGE são substituídos por dublês) e
abrir a tela; as listas que vêm do banco (marcas, frotas, tipos de logradouro), a extração e a gravação respondem com
erro. Em Linux, o `pyodbc` precisa do unixODBC instalado para ser importado.

Executável do ERP web (Windows): `pip install -r requirements-build.txt` num `.venv` dentro da pasta do sistema e
`build_erp_web.ps1`. O script gera `dist\erp-web\<NOME>\`, roda um teste rápido do executável (`--smoke-test`) e
falha se algum `.env`, `*.env` ou `credenciais*.json` aparecer dentro do pacote.

A pasta `exemplos/` tem dois documentos fictícios para testar com credenciais próprias: `cnh-ficticia.png` (CPF
000.000.000-00, que a conferência marca como inválido) e `nfe-ficticia.xml` (lido sem IA).

## Testes

Em cada pasta, com o `requirements.txt` daquele sistema instalado:

```
pip install pytest httpx
python -m pytest -q
```

Rodam sem rede e sem banco. Cobrem: dígitos verificadores (CPF, CNPJ numérico e alfanumérico, PIS, RENAVAM, chave
da NF-e) e a decomposição da chave; leitura do XML da NF-e; chave encontrada no texto de um PDF gerado no teste e no
código de barras de uma imagem e de um PDF sem texto; correção do que a IA leu errado a partir da chave; as rotas de
extração com a IA trocada por um dublê (XML não chama a IA, avisos só para o que está errado, tipo de arquivo
recusado); cache e `response_schema` na chamada ao Gemini; timeout virando mensagem clara e linha no log;
padronização de datas, RG, órgão expedidor, pesos, placa, chassi e nome abreviado; município por CEP e por nome
(abreviações e nomes antigos); os valores que chegam ao INSERT (tamanhos de coluna, datas como `datetime`, pesos que
precisam somar); e a ordem de leitura da configuração (`configuracao.py`). O workflow
`.github/workflows/testes.yml` roda as duas suítes no Windows a cada push e pull request.

## Estrutura

```
documentos/              motorista, veículo e parceiro (CNH, RG, CRLV, comprovantes)
  app.py                 rotas Flask: extrair_* (IA + conferência) e cadastrar_* (INSERT no ERP)
  ia_extracao.py         chamada ao Gemini, cache, log de uso e validações (dígitos verificadores)
  normalizacao.py        resposta da IA no formato das colunas do ERP
  configuracao.py        processo > .env > empresa.env comum
  erp_web_launcher.py    entrada do executável do ERP web
  build_erp_web.ps1      PyInstaller + teste rápido + barreira contra segredos no pacote
  templates/, static/    tela
  tests/
nota-fiscal/             NF-e: XML, PDF ou foto do DANFE
  app.py                 rotas: extrair_nft, cadastrar_nft, produtos e parceiros
  nfe.py                 XML da NF-e e chave de acesso pelo texto do PDF ou código de barras
  ia_extracao.py, configuracao.py, erp_web_launcher.py, build_erp_web.ps1   (iguais aos de documentos/)
  templates/, static/, tests/
exemplos/                documentos fictícios para teste manual
```

`ia_extracao.py`, `configuracao.py` e `tests/test_configuracao.py` são cópias idênticas nas duas pastas: cada sistema
é empacotado sozinho, sem depender do outro.

---

Código publicado para avaliação técnica. Sem licença de uso. Portfólio: https://matheusggl.pages.dev

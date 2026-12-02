import difflib
import os
import re
import sys
import unicodedata
from functools import lru_cache
import requests
import pyodbc
from flask import Flask, render_template, request, jsonify

import configuracao
import ia_extracao as ia
import normalizacao as nz

# --- 1. CAMINHOS (script ou executável PyInstaller --onedir) ---
if getattr(sys, 'frozen', False):
    # templates/static vêm embutidos; .env, empresa.env e credenciais.json ficam fora do pacote
    # (ao lado do .exe ou na pasta comum acima dele)
    pasta_recursos = sys._MEIPASS
    base_dir = os.path.dirname(sys.executable)
else:
    pasta_recursos = base_dir = os.path.dirname(os.path.abspath(__file__))

app = Flask(__name__, template_folder=os.path.join(pasta_recursos, 'templates'),
            static_folder=os.path.join(pasta_recursos, 'static'))
app.config['MAX_CONTENT_LENGTH'] = 30 * 1024 * 1024

# --- 2. VARIÁVEIS DE AMBIENTE E CREDENCIAIS DO GOOGLE ---
# Variáveis do processo > .env desta pasta > empresa.env comum (ver configuracao.py). Só caminhos no log.
arquivos_config = configuracao.carregar(base_dir)
print(f"Configuração: {', '.join(arquivos_config) or 'nenhum arquivo (só variáveis do processo)'}", flush=True)
ia.configurar(base_dir)

CATEGORIAS_CNH = nz.CATEGORIAS_CNH  # ACC não é categoria (é autorização à parte na CNH)

# --- FUNÇÕES AUXILIARES DE BASE DE DADOS ---
def get_db_connection():
    conn_str = (
        f"DRIVER={os.getenv('DB_DRIVER')};"
        f"SERVER={os.getenv('DB_SERVER')};"
        f"DATABASE={os.getenv('DB_DATABASE')};"
        f"UID={os.getenv('DB_USERNAME') or os.getenv('DB_USER')};"
        f"PWD={os.getenv('DB_PASSWORD')}"
    )
    return pyodbc.connect(conn_str, timeout=10)

# --- MUNICÍPIO / IBGE ---
# Abreviações e nomes antigos que aparecem em CNH, CRLV e comprovantes.
_ABREVIACOES = {'sta': 'santa', 'sto': 'santo', 'pres': 'presidente', 'gal': 'general', 'mal': 'marechal',
                'cel': 'coronel', 'dr': 'doutor', 'eng': 'engenheiro', 'gov': 'governador', 's': 'sao',
                'sra': 'senhora', 'cap': 'capitao', 'ten': 'tenente'}
_NOMES_ANTIGOS = {'embu': 'embu das artes', 'parati': 'paraty', 'moji mirim': 'mogi mirim',
                  'moji guacu': 'mogi guacu', 'moji das cruzes': 'mogi das cruzes'}


def remover_acentos(texto):
    if not texto: return ""
    return ''.join(c for c in unicodedata.normalize('NFD', texto) if unicodedata.category(c) != 'Mn')


def chave_municipio(nome):
    """'Sta. Bárbara D'Oeste' e 'SANTA BARBARA D OESTE' viram a mesma chave."""
    t = remover_acentos(str(nome or '')).lower()
    t = re.sub(r"[-'’`´.,]", ' ', t)
    t = ' '.join(_ABREVIACOES.get(p, p) for p in t.split())
    return _NOMES_ANTIGOS.get(t, t)


@lru_cache(maxsize=32)
def _municipios_da_uf(uf):
    """Municípios do IBGE por UF (mudam raramente; ficam em memória): {chave: (codigo, nome)}."""
    url = f"https://servicodados.ibge.gov.br/api/v1/localidades/estados/{uf}/municipios"
    resposta = requests.get(url, timeout=10)
    resposta.raise_for_status()
    return {chave_municipio(m['nome']): (str(m['id']), m['nome']) for m in resposta.json()}


@lru_cache(maxsize=512)
def _municipio_do_cep(cep):
    """ViaCEP devolve o código IBGE do CEP: mais confiável que comparar o nome."""
    resposta = requests.get(f"https://viacep.com.br/ws/{cep}/json/", timeout=8)
    resposta.raise_for_status()
    dados = resposta.json()
    if dados.get('erro') or not dados.get('ibge'):
        return None
    return {'codigo_ibge': str(dados['ibge']), 'municipio': dados.get('localidade'), 'uf': dados.get('uf')}


def localizar_municipio(municipio, uf, cep=None):
    """Código IBGE pelo CEP; senão pelo nome padronizado; senão pelo nome mais parecido (>= 88%).

    Devolve {'codigo_ibge', 'municipio', 'uf'} ou None. Falha de rede nunca derruba a extração.
    """
    cep = nz.cep(cep)
    if cep and len(cep) == 8:
        try:
            achado = _municipio_do_cep(cep)
            if achado and (not uf or achado['uf'] == uf.strip().upper()):
                return achado
        except Exception as e:
            print(f"Erro ViaCEP: {e}")
    municipio, uf = nz.separar_municipio_uf(municipio, uf)
    if not municipio or not uf:
        return None
    try:
        lista = _municipios_da_uf(uf)
    except Exception as e:
        print(f"Erro IBGE: {e}")
        return None
    chave = chave_municipio(municipio)
    if chave not in lista:
        parecidos = difflib.get_close_matches(chave, list(lista), n=1, cutoff=0.88)
        if not parecidos:
            return None
        chave = parecidos[0]
    codigo, nome = lista[chave]
    return {'codigo_ibge': codigo, 'municipio': nome, 'uf': uf}


def consultar_ibge(municipio, uf, cep=None):
    achado = localizar_municipio(municipio, uf, cep)
    return achado['codigo_ibge'] if achado else None


def documentos_enviados(limite=None):
    """Lê os arquivos do campo 'documento'. Devolve (documentos, resposta_de_erro)."""
    try:
        documentos = [d for d in ia.ler_uploads(request.files.getlist('documento')) if d[1] != 'text/xml']
    except ValueError as e:
        return None, (jsonify({"erro": str(e)}), 400)
    if not documentos:
        return None, (jsonify({"erro": "Nenhum ficheiro válido enviado (PDF ou imagem)."}), 400)
    return (documentos[:limite] if limite else documentos), None


def aplicar_mascara_telefone(tel):
    if not tel: return None
    t = ia.so_digitos(tel)
    if not t: return None
    if len(t) == 12: return f"({t[:3]}){t[3:8]}-{t[8:]}"
    elif len(t) == 11: return f"({t[:3]}){t[3:7]}-{t[7:]}"
    return t[:15]

# ==============================================================================
# ROTAS GERAIS
# ==============================================================================
@app.route('/')
def index():
    return render_template('index.html')


@app.route('/municipio_ibge', methods=['POST'])
def municipio_ibge():
    """Usado pela tela quando o usuário corrige a cidade ("Cidade / UF") ou o CEP."""
    d = request.get_json(silent=True) or {}
    achado = localizar_municipio(d.get('municipio'), d.get('uf'), d.get('cep'))
    return jsonify(achado or {'codigo_ibge': None})


# ==============================================================================
# MÓDULO: PARCEIRO COMERCIAL
# ==============================================================================
ESQUEMA_PARCEIRO = ia.esquema({
    'razao_social': 'Nome completo (pessoa física) ou razão social',
    'nome_fantasia': 'Nome fantasia, se houver',
    'municipio': 'Município do endereço (sem a UF)',
    'uf': {'descricao': 'UF do endereço', 'enum': ia.UFS},
    'cep': 'CEP, apenas números',
    'ie': 'RG (pessoa física), inscrição estadual (empresa) ou ISENTO',
    'cpf_cnpj': 'CPF ou CNPJ, sem pontuação (o CNPJ pode ter letras)',
    'logradouro': 'Logradouro do endereço',
    'bairro': 'Bairro',
    'numero': 'Número do endereço',
    'data_nascimento': 'DD/MM/AAAA',
    'nome_mae': 'Nome da mãe',
    'pis': 'PIS/NIS, apenas números',
    'rg_numero': 'Número do RG sem pontos e traço, mantendo o dígito final X quando houver',
    'rg_data_emissao': 'Data de expedição do RG, DD/MM/AAAA (não usar datas da CNH)',
    'rg_orgao_expedidor': 'Órgão expedidor e UF do RG, ex.: SSP/SP',
    'prontuario': 'Prontuário da CNH, apenas números',
    'cnh_numero': 'Nº de registro da CNH (campo 5), apenas números',
    'cnh_categoria': {'descricao': 'Categoria da CNH (campo 9 CAT HAB)', 'enum': CATEGORIAS_CNH},
    'cnh_validade': 'DD/MM/AAAA',
    'data_emissao_cnh': 'DD/MM/AAAA',
})
REGRAS_PARCEIRO = {
    'cpf_cnpj': 'cpf_cnpj', 'cep': 'cep', 'pis': 'pis', 'data_nascimento': 'nascimento',
    'rg_data_emissao': 'data_passada', 'data_emissao_cnh': 'data_passada', 'cnh_validade': 'validade_cnh',
}


def normalizar_parceiro(dados):
    """Padroniza a resposta da IA (in-place) para a tela: datas DD/MM/AAAA, documentos sem pontuação."""
    dados['cpf_cnpj'] = nz.alfanumerico(dados.get('cpf_cnpj')) or None
    dados['tipo_pessoa'] = nz.tipo_pessoa(dados['cpf_cnpj'])
    dados['cep'] = nz.cep(dados.get('cep'))
    dados['municipio'], dados['uf'] = nz.separar_municipio_uf(dados.get('municipio'), dados.get('uf'))
    for campo in ('data_nascimento', 'rg_data_emissao', 'cnh_validade', 'data_emissao_cnh'):
        dados[campo] = nz.data_tela(dados.get(campo)) or dados.get(campo)
    dados['rg_numero'] = nz.rg(dados.get('rg_numero'))
    dados['rg_orgao_expedidor'] = nz.orgao_expedidor(dados.get('rg_orgao_expedidor'))
    dados['cnh_categoria'] = nz.categoria_cnh(dados.get('cnh_categoria'))
    for campo in ('pis', 'prontuario', 'cnh_numero'):
        dados[campo] = ia.so_digitos(dados.get(campo)) or None
    return dados


@app.route('/extrair_parceiro', methods=['POST'])
def extrair_parceiro():
    documentos, erro = documentos_enviados()
    if erro: return erro

    prompt = """
    Você é um sistema especialista em extração de dados de documentos brasileiros.
    Você receberá um ou mais documentos pertencentes à mesma pessoa ou empresa (ex: CNH, RG, Comprovante de Endereço, Cartão CNPJ, PIS).
    Analise TODOS os documentos enviados simultaneamente, cruze as informações entre eles e extraia os dados para montar um perfil único e consolidado.

    REGRAS CRÍTICAS:
    1. ZERO ALUCINAÇÃO: Se a informação não existir em NENHUM dos documentos, retorne null.
    2. NOME / RAZÃO SOCIAL: Se for Pessoa Física (CNH, RG), extraia o NOME COMPLETO na "razao_social". Se for empresa, extraia a Razão Social.
    3. RG / INSCRIÇÃO ESTADUAL: Se for Pessoa Física, extraia o número do RG na "ie". Se for Empresa, extraia a Inscrição Estadual. Se isento, retorne "ISENTO".
    4. DADOS DO RG: número (mantenha o dígito final X quando houver), órgão expedidor com a UF (ex: SSP/SP) e data de expedição do RG. Não use datas da CNH para o RG.
    5. DADOS EXCLUSIVOS CNH: Extraia o Prontuário, Número de Registro (CNH), Categoria (ex: AE, AB - ignore letras soltas e o campo ACC), Data de Emissão e Validade da CNH.
    6. PIS: Apenas números.
    7. DATAS: Formato DD/MM/AAAA, exatamente como no documento.

    """
    try:
        dados = normalizar_parceiro(ia.extrair_json(documentos, prompt, ESQUEMA_PARCEIRO, rotulo='parceiro'))
        dados["avisos"] = ia.validar(dados, REGRAS_PARCEIRO)

        achado = localizar_municipio(dados.get("municipio"), dados.get("uf"), dados.get("cep"))
        dados["codigo_ibge"] = achado and achado['codigo_ibge']
        if achado:
            dados["municipio"], dados["uf"] = achado['municipio'], achado['uf']

        # Depois do nome oficial do IBGE, para o cadastro reconhecer a cidade e não repeti-la
        if not dados.get("nome_fantasia") and dados.get("razao_social") and dados.get("municipio"):
            dados["nome_fantasia"] = f"{dados['razao_social']} - {dados['municipio']}"
        return jsonify(dados)
    except Exception as e:
        print(f"Erro IA Parceiro (Multi-arquivo): {e}")
        return jsonify({"erro": str(e)}), 500

@app.route('/cadastrar_parceiro', methods=['POST'])
def cadastrar_parceiro():
    dados = request.json

    codigo_ibge = dados.get('codigo_ibge')
    tipo_pessoa = dados.get('tipo_pessoa') if dados.get('tipo_pessoa') in ('F', 'J') else nz.tipo_pessoa(dados.get('CPF_CNPJ_LIDO'))
    razao_social = nz.maiusculo(dados.get('razao_social'), 80)
    if not razao_social:
        return jsonify({"erro": "Preencha a Razão Social / nome."}), 400

    # CPF/CNPJ com máscara do ERP; o CNPJ alfanumérico mantém as letras
    documento = nz.alfanumerico(dados.get('CPF_CNPJ_LIDO'))
    cpf = cnpj = None
    if tipo_pessoa == 'F':
        cpf = nz.formatar_cpf_cnpj(documento) if len(documento) == 11 else nz.texto(dados.get('CPF_CNPJ_LIDO'), 14)
    else:
        cnpj = nz.formatar_cpf_cnpj(documento) if len(documento) == 14 else nz.texto(dados.get('CPF_CNPJ_LIDO'), 20)

    conta_contabil = '9.9.9.01.001' if tipo_pessoa == 'J' else '9.9.9.01.002'  # plano de contas fictício

    telefone1_cru = dados.get('telefone1')
    telefone2_cru = dados.get('telefone2')
    if not telefone2_cru or str(telefone2_cru).strip() == "":
        telefone2_cru = telefone1_cru

    conn = None
    try:
        conn = get_db_connection()
        cursor = conn.cursor()

        municipio_id = None
        nome_cidade = ""
        if codigo_ibge:
            cursor.execute("SELECT municipio_id, descricao FROM municipios WHERE codigo_ibge = ?", (codigo_ibge,))
            row = cursor.fetchone()
            if row:
                municipio_id = row[0]
                nome_cidade = str(row[1]).strip() if row[1] else ""

        if not municipio_id:
             return jsonify({"erro": "Município não encontrado na base de dados (municipios) para este IBGE. Corrija a cidade na tela."}), 400

        cursor.execute("SELECT MAX(codigo) FROM parceiros")
        max_id_row = cursor.fetchone()
        novo_id = (max_id_row[0] + 1) if max_id_row and max_id_row[0] is not None else 1

        nome_abreviado_tela = nz.texto(dados.get('nome_abreviado')) or razao_social
        # Compara sem acento: "São Paulo" já contém "SAO PAULO" e não deve repetir a cidade
        if nome_cidade and remover_acentos(nome_cidade).upper() not in remover_acentos(nome_abreviado_tela).upper():
            nome_abreviado_final = f"{nome_abreviado_tela} - {nome_cidade.upper()}"
        else:
            nome_abreviado_final = nome_abreviado_tela

        # No ERP original este INSERT também preenche dezenas de colunas de parâmetros fiscais e de
        # cobrança com valores fixos da empresa; nesta cópia ficaram só as colunas com significado.
        sql_insert = """
            INSERT INTO parceiros (
                codigo, filial_id, razao_social, nome_abreviado, cep, inscricao_estadual, tipo_pessoa,
                cpf, cnpj, situacao, classificacao, tipo_logradouro, logradouro,
                bairro, municipio_id, complemento, numero, telefone1, telefone2,
                regiao_id, nome_mae, numero_inss, data_nascimento, autonomo, vale_pedagio_id,
                atualizado_em, incluido_em, atualizado_por, incluido_por, empresa_id, pais, conta_contabil
            )
            VALUES (
                ?, 1, ?, ?, ?, ?, ?,
                ?, ?, 'A', 3, 'RUA', ?,
                ?, ?, ?, ?, ?, ?,
                0, ?, ?, ?, ?, ?,
                GETDATE(), GETDATE(), 'BOT_EXTRACAO', 'BOT_EXTRACAO', 1, 'BRASIL', ?
            )
        """

        # Tamanhos e tipos iguais aos das colunas da parceiros (texto maior faz o INSERT falhar)
        valores = (
            novo_id,
            razao_social,
            nz.texto(nome_abreviado_final, 50),
            nz.formatar_cep(dados.get('cep')),
            nz.texto(dados.get('inscricao_estadual'), 16),
            tipo_pessoa,
            cpf,
            cnpj,
            nz.texto(dados.get('logradouro'), 80),
            nz.texto(dados.get('bairro'), 80),
            municipio_id,
            nz.texto(dados.get('complemento'), 100),
            nz.inteiro(dados.get('numero'), maximo=2_147_483_647),
            aplicar_mascara_telefone(telefone1_cru),
            aplicar_mascara_telefone(telefone2_cru),
            nz.texto(dados.get('nome_mae'), 50),
            nz.texto(dados.get('numero_inss'), 15),
            nz.data_banco(dados.get('data_nascimento')),
            nz.inteiro(dados.get('autonomo')),
            dados.get('vale_pedagio_id'),
            conta_contabil
        )

        cursor.execute(sql_insert, valores)
        conn.commit()

        return jsonify({"status": "sucesso", "codigo_gerado": str(novo_id), "mensagem": f"Sucesso! Parceiro Comercial registrado com o Código: {novo_id}"})

    except Exception as e:
        if conn: conn.rollback()
        print(f"Erro Base de Dados Parceiro: {e}")
        return jsonify({"erro": f"Erro ao gravar na base de dados:\n{str(e)}"}), 500
    finally:
        if conn: conn.close()

# ==============================================================================
# MÓDULO: VEÍCULO
# ==============================================================================

@app.route('/marcas_veiculo', methods=['GET'])
def marcas_veiculo():
    conn = None
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT marca_id, descricao FROM marcas_veiculo WHERE empresa_id IN (1) ORDER BY descricao")
        marcas = [{"marca_id": row[0], "descricao": row[1].strip() if row[1] else ""} for row in cursor.fetchall()]
        return jsonify(marcas)
    except Exception as e:
        return jsonify({"erro": str(e)}), 500
    finally:
        if conn: conn.close()

@app.route('/modelos_veiculo/<int:marca_id>', methods=['GET'])
def modelos_veiculo(marca_id):
    conn = None
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        query = "SELECT modelo_id, descricao FROM modelos_veiculo WHERE empresa_id IN (1) AND marca_id = ? AND ISNULL(tipo_uso,'V') = 'V' ORDER BY descricao"
        cursor.execute(query, (marca_id,))
        modelos = [{"modelo_id": row[0], "descricao": row[1].strip() if row[1] else ""} for row in cursor.fetchall()]
        return jsonify(modelos)
    except Exception as e:
        return jsonify({"erro": str(e)}), 500
    finally:
        if conn: conn.close()

@app.route('/frotas_veiculo', methods=['GET'])
def frotas_veiculo():
    conn = None
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT frota_id, descricao FROM frotas WHERE empresa_id IN (1) ORDER BY descricao")
        frotas = [{"frota_id": row[0], "descricao": row[1].strip() if row[1] else ""} for row in cursor.fetchall()]
        return jsonify(frotas)
    except Exception as e:
        return jsonify({"erro": str(e)}), 500
    finally:
        if conn: conn.close()

@app.route('/buscar_proprietario', methods=['POST'])
def buscar_proprietario():
    dados = request.json
    cpf_cnpj_formatado = nz.formatar_cpf_cnpj(dados.get('cpf_cnpj', ''))
    if not cpf_cnpj_formatado: return jsonify({"encontrado": False})

    conn = None
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        query = "SELECT codigo, nome_abreviado FROM parceiros WHERE empresa_id = 1 AND (cnpj = ? OR cpf = ?)"
        cursor.execute(query, (cpf_cnpj_formatado, cpf_cnpj_formatado))
        row = cursor.fetchone()

        if row: return jsonify({"encontrado": True, "proprietario_id": row[0], "nome": row[1]})
        else: return jsonify({"encontrado": False})
    except Exception as e:
        return jsonify({"erro": str(e)}), 500
    finally:
        if conn: conn.close()

ESQUEMA_VEICULO = ia.esquema({
    'placa': 'Placa, ex.: ABC-1234 ou ABC-1B34',
    'ano_fabricacao': 'YYYY',
    'ano_modelo': 'YYYY',
    'eixos': 'Número de eixos',
    'numero_crv': 'NÚMERO DO CRV, apenas números (não é o código de segurança do CLA)',
    'chassi': 'Chassi (VIN)',
    'municipio': 'Município do campo LOCAL (sem a UF)',
    'uf': {'descricao': 'UF do campo LOCAL', 'enum': ia.UFS},
    'cor': 'Cor predominante',
    'cpf_cnpj_proprietario': 'CPF/CNPJ do proprietário, sem pontuação',
    'renavam': 'Código RENAVAM, apenas números',
    'pbt': 'PESO BRUTO TOTAL exatamente como impresso (ex.: 45,00)',
    'capacidade': 'CAPACIDADE exatamente como impressa (ex.: 30,00); null se vazia',
    'cmt': 'CMT exatamente como impresso (ex.: 74,00); null se vazio',
})
REGRAS_VEICULO = {
    'placa': 'placa', 'chassi': 'chassi', 'renavam': 'renavam', 'cpf_cnpj_proprietario': 'cpf_cnpj',
    'ano_fabricacao': 'ano', 'ano_modelo': 'ano',
}


def normalizar_veiculo(dados):
    """Padroniza a resposta da IA (in-place) e calcula os pesos em kg.

    PBT = tara + lotação. O CRLV traz PBT e capacidade (em toneladas, sem a unidade), não a tara.
    """
    dados['placa'] = nz.placa(dados.get('placa'))
    dados['chassi'] = nz.chassi(dados.get('chassi'))
    dados['renavam'] = ia.so_digitos(dados.get('renavam')) or None
    dados['numero_crv'] = ia.so_digitos(dados.get('numero_crv')) or None
    for campo in ('ano_fabricacao', 'ano_modelo'):
        dados[campo] = ia.so_digitos(dados.get(campo))[:4] or None
    eixos = nz.inteiro(dados.get('eixos'), maximo=20)
    dados['eixos'] = str(eixos) if eixos else None
    dados['cpf_cnpj_proprietario'] = nz.alfanumerico(dados.get('cpf_cnpj_proprietario')) or None
    dados['municipio'], dados['uf'] = nz.separar_municipio_uf(dados.get('municipio'), dados.get('uf'))

    pbt = nz.peso_kg(dados.get('pbt'))
    lotacao = nz.peso_kg(dados.get('capacidade'))
    dados['pbt_kg'] = pbt
    dados['lotacao_kg'] = lotacao
    # Só calcula a tara quando os pesos fecham; senão o usuário confere (há CRLV com PBT errado no DETRAN)
    dados['tara_kg'] = pbt - lotacao if pbt and lotacao and lotacao < pbt else None
    dados['cmt_t'] = nz.peso_t(dados.get('cmt'))
    return dados


def avisos_veiculo(dados):
    avisos = ia.validar(dados, REGRAS_VEICULO)
    if dados.get('pbt_kg') and not 1000 <= dados['pbt_kg'] <= 80000:
        avisos['pbt_kg'] = 'Peso bruto fora do esperado (1.000 a 80.000 kg) — confira no CRLV.'
    pbt, lotacao = dados.get('pbt_kg'), dados.get('lotacao_kg')
    if pbt and lotacao and lotacao >= pbt:
        avisos['tara_kg'] = (f'No CRLV o PBT ({pbt:,} kg) é menor que a capacidade ({lotacao:,} kg). '
                             'Confira os pesos e preencha a tara.').replace(',', '.')
    elif not dados.get('tara_kg'):
        avisos['tara_kg'] = 'Tara não calculada (CRLV sem PBT ou sem capacidade de carga) — preencha tara e lotação.'
    if dados.get('numero_crv') and len(dados['numero_crv']) > 12:
        avisos['numero_crv'] = 'Número do CRV com mais de 12 dígitos — confira (não é o código do CLA).'
    return avisos


@app.route('/extrair_veiculo', methods=['POST'])
def extrair_veiculo():
    documentos, erro = documentos_enviados(limite=1)
    if erro: return erro

    prompt = """
    Você é um sistema especialista em extração de dados de documentos veiculares brasileiros (CRLV).
    Extraia os dados solicitados.
    REGRAS CRÍTICAS:
    1. PLACA: Retorne sempre com traço (ex: ABC-1234 ou ABC-1B34).
    2. PESOS: Copie PESO BRUTO TOTAL, CAPACIDADE e CMT exatamente como impressos, sem converter. Se o campo estiver vazio, retorne null.
    3. EIXOS: Apenas o número.
    4. CRV: Use o campo "NÚMERO DO CRV". Não confunda com o "CÓDIGO DE SEGURANÇA DO CLA".
    5. CPF/CNPJ DO PROPRIETÁRIO: É OBRIGATÓRIO! Procure ativamente a sequência perto do "NOME" ou "NOME/RAZÃO SOCIAL". Retorne sem pontuação.
    6. MUNICÍPIO: Do campo "LOCAL", separando o município da UF.

    """

    conn = None
    try:
        dados = normalizar_veiculo(ia.extrair_json(documentos, prompt, ESQUEMA_VEICULO, rotulo='veiculo'))
        dados["avisos"] = avisos_veiculo(dados)

        achado = localizar_municipio(dados.get("municipio"), dados.get("uf"))
        dados["codigo_ibge"] = achado and achado['codigo_ibge']
        if achado:
            dados["municipio"], dados["uf"] = achado['municipio'], achado['uf']

        cpf_cnpj_formatado = nz.formatar_cpf_cnpj(dados.get("cpf_cnpj_proprietario"))
        dados["proprietario_id"] = None
        dados["proprietario_encontrado"] = False

        if cpf_cnpj_formatado:
            conn = get_db_connection()
            cursor = conn.cursor()
            query = "SELECT codigo FROM parceiros WHERE empresa_id = 1 AND (cnpj = ? OR cpf = ?)"
            cursor.execute(query, (cpf_cnpj_formatado, cpf_cnpj_formatado))
            row = cursor.fetchone()
            if row:
                dados["proprietario_id"] = row[0]
                dados["proprietario_encontrado"] = True

        return jsonify(dados)

    except Exception as e:
        print(f"Erro IA Veículo: {e}")
        return jsonify({"erro": str(e)}), 500
    finally:
        if conn: conn.close()

@app.route('/cadastrar_veiculo', methods=['POST'])
def cadastrar_veiculo():
    dados = request.json

    placa = nz.placa(dados.get('placa'))
    codigo = nz.alfanumerico(placa)
    codigo_ibge = dados.get('codigo_ibge')

    # Colunas obrigatórias na veiculos (NOT NULL): melhor avisar na tela do que falhar no INSERT
    pbt = nz.peso_kg(dados.get('peso_bruto_kg'))
    tara = nz.peso_kg(dados.get('tara_kg'))
    lotacao = nz.peso_kg(dados.get('lotacao_kg'))
    eixos = nz.inteiro(dados.get('eixos'), maximo=32767)
    chassi = nz.chassi(dados.get('chassi'))
    faltando = [nome for nome, valor in (('placa', codigo), ('chassi', chassi), ('eixos', eixos),
                                         ('tara', tara), ('lotação', lotacao)) if not valor]
    if faltando:
        return jsonify({"erro": f"Preencha: {', '.join(faltando)}."}), 400
    pbt = pbt or tara + lotacao
    if tara + lotacao != pbt:
        return jsonify({"erro": f"Tara ({tara} kg) + lotação ({lotacao} kg) deveria dar o PBT ({pbt} kg). Confira os pesos."}), 400

    conn = None
    try:
        conn = get_db_connection()
        cursor = conn.cursor()

        municipio_id = None
        if codigo_ibge:
            cursor.execute("SELECT municipio_id FROM municipios WHERE codigo_ibge = ?", (codigo_ibge,))
            row = cursor.fetchone()
            if row: municipio_id = row[0]

        if not municipio_id:
            return jsonify({"erro": "Município não encontrado na base de dados (municipios) para este IBGE. Corrija a cidade na tela."}), 400

        # Como no cadastro de parceiro, as colunas de parâmetros fixos do ERP (combustível, carroceria,
        # centro de custo etc.) foram omitidas nesta cópia.
        sql_insert = """
            INSERT INTO veiculos (
                codigo, placa, ano_fabricacao, ano_modelo, filial_id, tipo_veiculo, eixos, numero_crv,
                chassi, unidade_id, municipio_id, cor, proprietario_id, tipo_vinculo, renavam,
                cadastrado_em, incluido_por, tara_kg, lotacao_kg, peso_bruto_kg, cmt_t, empresa_id,
                marca_id, modelo_id, frota_id, rastreador_id, registro_antt, numero_rastreador,
                atualizado_em, atualizado_por, situacao, incluido_em
            ) VALUES (
                ?, ?, ?, ?, 1, ?, ?, ?,
                ?, ?, ?, ?, ?, ?, ?,
                GETDATE(), 'BOT_EXTRACAO', ?, ?, ?, ?, 1,
                ?, ?, ?, ?, ?, ?,
                GETDATE(), 'BOT_EXTRACAO', '1', GETDATE()
            )
        """

        # Tamanhos e tipos iguais aos das colunas da veiculos
        valores = (
            codigo[:8],
            placa[:8],
            nz.inteiro(dados.get('ano_fabricacao'), maximo=9999),
            nz.inteiro(dados.get('ano_modelo'), maximo=9999),
            nz.texto(dados.get('tipo_veiculo'), 30),
            eixos,
            nz.inteiro(dados.get('numero_crv'), maximo=999_999_999_999),
            chassi[:20],
            dados.get('unidade_id'),
            municipio_id,
            nz.texto(dados.get('cor'), 15),
            dados.get('proprietario_id'),
            nz.texto(dados.get('tipo_vinculo'), 1),
            ia.so_digitos(dados.get('renavam'))[:12] or None,
            tara,
            lotacao,
            pbt,
            nz.peso_t(dados.get('cmt_t')),
            dados.get('marca_id'),
            dados.get('modelo_id'),
            dados.get('frota_id'),
            dados.get('rastreador_id'),
            nz.texto(dados.get('registro_antt'), 20),
            nz.texto(dados.get('numero_rastreador'), 20)
        )

        cursor.execute(sql_insert, valores)
        conn.commit()

        return jsonify({"status": "sucesso", "codigo_gerado": str(codigo), "mensagem": f"Sucesso! Veículo {codigo} foi cadastrado!"})

    except Exception as e:
        if conn: conn.rollback()
        print(f"Erro Base de Dados Veículo: {e}")
        return jsonify({"erro": f"Erro ao gravar na base de dados:\n{str(e)}"}), 500
    finally:
        if conn: conn.close()

# ==============================================================================
# MÓDULO: MOTORISTA
# ==============================================================================

@app.route('/tipos_logradouro', methods=['GET'])
def tipos_logradouro():
    conn = None
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT codigo FROM tipos_logradouro WHERE codigo IS NOT NULL ORDER BY codigo")
        logradouros = [row[0].strip() for row in cursor.fetchall() if row[0]]
        return jsonify(logradouros)
    except Exception as e:
        print(f"Erro ao buscar logradouros: {e}")
        return jsonify({"erro": str(e)}), 500
    finally:
        if conn: conn.close()

ESQUEMA_MOTORISTA = ia.esquema({
    'nome_completo': 'Nome completo',
    'cpf': 'CPF, apenas números',
    'pis': 'PIS/NIS, apenas números',
    'cep': 'CEP, apenas números',
    'logradouro': 'Logradouro',
    'numero': 'Número do endereço',
    'bairro': 'Bairro',
    'municipio_end': 'Município do endereço (sem a UF)',
    'uf_end': {'descricao': 'UF do endereço', 'enum': ia.UFS},
    'data_nascimento': 'DD/MM/AAAA',
    'rg_numero': 'Número do RG sem pontos e traço, mantendo o dígito final X quando houver',
    'rg_data_emissao': 'Data de expedição do RG, DD/MM/AAAA (não usar datas da CNH)',
    'rg_orgao_expedidor': 'Órgão expedidor, ex.: SSP, DETRAN',
    'municipio_rg': 'Município de emissão do RG',
    'uf_rg': {'descricao': 'UF do RG', 'enum': ia.UFS},
    'prontuario': 'Prontuário (vertical, ao lado da foto), apenas números',
    'data_emissao_cnh': 'DD/MM/AAAA',
    'municipio_prontuario': 'Município do prontuário',
    'uf_prontuario': {'descricao': 'UF do prontuário', 'enum': ia.UFS},
    'cnh_numero': 'Nº de registro da CNH (campo 5), apenas números',
    'municipio_cnh': 'Município de emissão da CNH',
    'uf_cnh': {'descricao': 'UF da CNH', 'enum': ia.UFS},
    'cnh_categoria': {'descricao': 'Categoria (campo 9 CAT HAB)', 'enum': CATEGORIAS_CNH},
    'cnh_validade': 'DD/MM/AAAA',
    'nome_mae': 'Nome da mãe',
})
REGRAS_MOTORISTA = {
    'cpf': 'cpf', 'pis': 'pis', 'cep': 'cep', 'data_nascimento': 'nascimento',
    'rg_data_emissao': 'data_passada', 'data_emissao_cnh': 'data_passada', 'cnh_validade': 'validade_cnh',
}


def normalizar_motorista(dados):
    """Padroniza a resposta da IA (in-place) para a tela."""
    dados['cpf'] = nz.alfanumerico(dados.get('cpf')) or None
    dados['cep'] = nz.cep(dados.get('cep'))
    for campo in ('data_nascimento', 'rg_data_emissao', 'data_emissao_cnh', 'cnh_validade'):
        dados[campo] = nz.data_tela(dados.get(campo)) or dados.get(campo)
    dados['rg_numero'] = nz.rg(dados.get('rg_numero'))
    dados['rg_orgao_expedidor'] = nz.orgao_expedidor(dados.get('rg_orgao_expedidor'), dados.get('uf_rg'))
    dados['cnh_categoria'] = nz.categoria_cnh(dados.get('cnh_categoria'))
    for campo in ('pis', 'prontuario', 'cnh_numero'):
        dados[campo] = ia.so_digitos(dados.get(campo)) or None
    for municipio, uf in (('municipio_end', 'uf_end'), ('municipio_rg', 'uf_rg'),
                          ('municipio_prontuario', 'uf_prontuario'), ('municipio_cnh', 'uf_cnh')):
        dados[municipio], dados[uf] = nz.separar_municipio_uf(dados.get(municipio), dados.get(uf))
    return dados


@app.route('/extrair_motorista', methods=['POST'])
def extrair_motorista():
    documentos, erro = documentos_enviados()
    if erro: return erro

    prompt = """
    Você é um sistema especialista em extração de dados de documentos de motoristas brasileiros (CNH, RG, Comprovante de Endereço, Carteira de Trabalho).
    Você receberá VÁRIOS documentos da mesma pessoa. Cruze os dados entre eles para extrair todas as informações abaixo.

    REGRAS CRÍTICAS:
    1. ZERO ALUCINAÇÃO: Se não existir, retorne null.
    2. NOME: Pegue o nome completo da pessoa.
    3. RG e ÓRGÃO EXPEDIDOR: Separe o número do RG do Órgão Expedidor. No "rg_numero", retorne o número sem pontos e traço, mantendo o dígito final X quando houver. No "rg_orgao_expedidor" retorne apenas as letras do órgão (ex: SSP, DETRAN) e a UF em "uf_rg".
    4. DATA DO RG: "rg_data_emissao" é a data de expedição do próprio RG. Se o RG não foi enviado ou a data não aparece, retorne null; nunca use datas da CNH.
    5. DATAS: Formato DD/MM/AAAA, exatamente como no documento.
    6. CNH PRONTUÁRIO: O prontuário é o número impresso na VERTICAL, acompanhando a margem esquerda da foto do motorista.
    7. CNH NÚMERO DE REGISTRO: O número da CNH (Registro) fica no campo "5 Nº REGISTRO" e geralmente é impresso em vermelho.
    8. CATEGORIA DA CNH: Extraia APENAS o valor que estiver dentro do pequeno campo "9 CAT HAB" (ex: AE, AB). IGNORE letras soltas pelo documento e o campo ACC.
    9. CNH VALIDADE e EMISSÃO: Preste atenção às datas na CNH. A validade fica no campo "4b VALIDADE".
    10. PIS/NIS: Apenas números.

    """
    try:
        dados = normalizar_motorista(ia.extrair_json(documentos, prompt, ESQUEMA_MOTORISTA, rotulo='motorista'))
        dados["avisos"] = ia.validar(dados, REGRAS_MOTORISTA)
        if dados.get('rg_numero') and not dados.get('rg_data_emissao'):
            dados["avisos"]['rg_data_emissao'] = 'Data de emissão do RG não encontrada — preencha pelo RG.'

        dados["ibge_end"] = consultar_ibge(dados.get("municipio_end"), dados.get("uf_end"), dados.get("cep"))
        dados["ibge_rg"] = consultar_ibge(dados.get("municipio_rg"), dados.get("uf_rg"))
        dados["ibge_prontuario"] = consultar_ibge(dados.get("municipio_prontuario"), dados.get("uf_prontuario"))
        dados["ibge_cnh"] = consultar_ibge(dados.get("municipio_cnh"), dados.get("uf_cnh"))

        return jsonify(dados)
    except Exception as e:
        print(f"Erro IA Motorista: {e}")
        return jsonify({"erro": str(e)}), 500

@app.route('/cadastrar_motorista', methods=['POST'])
def cadastrar_motorista():
    dados = request.json

    # Apenas formata o PIS, sem bloquear se estiver vazio
    pis = ia.so_digitos(dados.get('pis'))

    conn = None
    try:
        conn = get_db_connection()
        cursor = conn.cursor()

        def obter_municipio(codigo_ibge):
            if not codigo_ibge: return None
            cursor.execute("SELECT municipio_id FROM municipios WHERE codigo_ibge = ?", (codigo_ibge,))
            row = cursor.fetchone()
            return row[0] if row else None

        municipio_end = obter_municipio(dados.get('IBGE_END'))
        municipio_rg = obter_municipio(dados.get('IBGE_RG'))
        municipio_prontuario = obter_municipio(dados.get('IBGE_PRONTUARIO'))
        municipio_cnh = obter_municipio(dados.get('IBGE_CNH'))

        if not municipio_end:
            municipio_end = municipio_cnh
        if not municipio_end:
            municipio_end = municipio_rg

        if not municipio_end:
            return jsonify({"erro": "Município não encontrado na base de dados (municipios). Envie um documento que contenha uma cidade válida."}), 400

        municipio_rg_final = municipio_rg
        if not municipio_rg_final:
            municipio_rg_final = municipio_cnh
        if not municipio_rg_final:
            municipio_rg_final = municipio_end

        nome_completo = nz.maiusculo(dados.get('nome'), 60)

        celular_cru = dados.get('celular')
        telefone_cru = dados.get('telefone')

        if not telefone_cru or str(telefone_cru).strip() == "":
            telefone_cru = celular_cru

        cursor.execute("SELECT MAX(codigo) FROM motoristas")
        max_id_row = cursor.fetchone()
        novo_codigo = (max_id_row[0] + 1) if max_id_row and max_id_row[0] is not None else 1

        sql_insert = """
            INSERT INTO motoristas (
                codigo, nome, nome_abreviado, tipo, cadastrado_em, incluido_em, incluido_por, atualizado_em, atualizado_por,
                cpf, pis, cep, tipo_logradouro, logradouro, numero, bairro, municipio_id, data_nascimento,
                telefone, celular, filial_id, placa_vinculada, rg_numero, rg_emissao, rg_municipio_id, rg_orgao, cnh_prontuario,
                cnh_emissao, cnh_prontuario_municipio_id, cnh_numero, cnh_data, cnh_municipio_id, cnh_categoria, cnh_validade, numero_inss, nome_mae,
                empresa_id, veiculo_fixo, situacao
            ) VALUES (
                ?, UPPER(?), ?, 'M', GETDATE(), GETDATE(), 'BOT_EXTRACAO', GETDATE(), 'BOT_EXTRACAO',
                ?, ?, ?, UPPER(?), UPPER(?), ?, UPPER(?), ?, ?,
                ?, ?, 1, UPPER(?), ?, ?, ?, UPPER(?), ?,
                ?, ?, ?, ?, ?, UPPER(?), ?, ?, UPPER(?), 1, ?, 'A'
            )
        """

        veiculo_fixo = dados.get('veiculo_fixo') if dados.get('veiculo_fixo') in ('S', 'N') else 'N'
        placa_vinculada = None if veiculo_fixo == 'N' else (nz.alfanumerico(dados.get('placa_vinculada'))[:8] or None)

        # Tamanhos e tipos iguais aos das colunas da motoristas (texto maior faz o INSERT falhar);
        # datas vão como datetime (nunca texto ambíguo nem '' que o SQL Server grava como 01/01/1900)
        valores = (
            novo_codigo,
            nome_completo,
            nz.nome_abreviado(nome_completo, 20),
            nz.formatar_cpf_cnpj(dados.get('cpf')) if nz.tipo_pessoa(dados.get('cpf')) == 'F'
            else (nz.alfanumerico(dados.get('cpf'))[:15] or None),  # CNPJ formatado não cabe em 15
            pis[:16] or None,
            nz.formatar_cep(dados.get('cep')),
            nz.texto(dados.get('tipo_logradouro'), 10),
            nz.texto(dados.get('logradouro'), 40),
            nz.inteiro(dados.get('numero'), maximo=2_147_483_647),
            nz.texto(dados.get('bairro'), 30),
            municipio_end,
            nz.data_banco(dados.get('data_nascimento')),
            aplicar_mascara_telefone(telefone_cru),
            aplicar_mascara_telefone(celular_cru),
            placa_vinculada,
            (nz.rg(dados.get('rg_numero')) or '')[:15] or None,
            nz.data_banco(dados.get('rg_emissao')),
            municipio_rg_final,
            nz.orgao_expedidor(dados.get('rg_orgao')),
            ia.so_digitos(dados.get('cnh_prontuario'))[:11] or None,
            nz.data_banco(dados.get('cnh_emissao')),
            municipio_prontuario,
            ia.so_digitos(dados.get('cnh_numero'))[:12] or None,
            nz.data_banco(dados.get('cnh_data')),
            municipio_cnh,
            nz.categoria_cnh(dados.get('cnh_categoria')),
            nz.data_banco(dados.get('cnh_validade')),
            pis[:12] or None,
            nz.texto(dados.get('nome_mae'), 50),
            veiculo_fixo
        )

        cursor.execute(sql_insert, valores)
        conn.commit()

        return jsonify({
            "status": "sucesso",
            "codigo_gerado": str(novo_codigo),
            "mensagem": f"Sucesso! Motorista registrado com o Código: {novo_codigo}"
        })

    except Exception as e:
        if conn: conn.rollback()
        print(f"Erro Base de Dados Motorista: {e}")
        return jsonify({"erro": f"Erro ao gravar na base de dados:\n{str(e)}"}), 500
    finally:
        if conn: conn.close()

if __name__ == '__main__':
    porta = int(os.environ.get('PORTA', 8080))
    try:
        from waitress import serve
    except ImportError:  # sem waitress instalado: servidor de desenvolvimento do Flask
        app.run(host='0.0.0.0', port=porta, debug=False)
    else:
        serve(app, host='0.0.0.0', port=porta, threads=8)

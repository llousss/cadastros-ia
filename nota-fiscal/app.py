import os
import sys
import requests
import pyodbc
from flask import Flask, render_template, request, jsonify

import configuracao
import ia_extracao as ia
import nfe

# --- CONFIGURAÇÕES INICIAIS ---
if getattr(sys, 'frozen', False):
    # Executável (PyInstaller --onedir): templates/static vêm embutidos; .env, empresa.env e
    # credenciais.json ficam fora do pacote (ao lado do .exe ou na pasta comum acima dele).
    pasta_recursos = sys._MEIPASS
    base_dir = os.path.dirname(sys.executable)
else:
    pasta_recursos = base_dir = os.path.dirname(os.path.abspath(__file__))

app = Flask(__name__, template_folder=os.path.join(pasta_recursos, 'templates'),
            static_folder=os.path.join(pasta_recursos, 'static'))
app.config['MAX_CONTENT_LENGTH'] = 30 * 1024 * 1024

# Variáveis do processo > .env desta pasta > empresa.env comum (ver configuracao.py). Só caminhos no log.
arquivos_config = configuracao.carregar(base_dir)
print(f"Configuração: {', '.join(arquivos_config) or 'nenhum arquivo (só variáveis do processo)'}", flush=True)
ia.configurar(base_dir)

# --- FUNÇÕES DE BANCO DE DADOS ---
def get_db_connection():
    driver = (os.getenv('DB_DRIVER') or '').strip()
    if driver.strip('{}') not in pyodbc.drivers():
        # DB_DRIVER vazio ou não instalado nesta máquina: usa o melhor driver SQL Server disponível
        drivers_sql = [d for d in pyodbc.drivers() if 'SQL Server' in d]
        if not drivers_sql: raise Exception("Nenhum driver SQL Server encontrado.")
        driver = '{' + next((d for d in drivers_sql if 'ODBC Driver' in d), drivers_sql[0]) + '}'

    conn_str = (
        f"DRIVER={driver};"
        f"SERVER={os.getenv('DB_SERVER')};"
        f"DATABASE={os.getenv('DB_DATABASE')};"
        f"UID={os.getenv('DB_USERNAME') or os.getenv('DB_USER')};"
        f"PWD={os.getenv('DB_PASSWORD')}"
    )
    return pyodbc.connect(conn_str, timeout=10)

def limpar_numeros(texto):
    if not texto: return ""
    return ''.join(filter(str.isdigit, str(texto)))

def formatar_cnpj_cpf(documento_limpo):
    if len(documento_limpo) == 11:
        return f"{documento_limpo[:3]}.{documento_limpo[3:6]}.{documento_limpo[6:9]}-{documento_limpo[9:]}"
    elif len(documento_limpo) == 14:
        return f"{documento_limpo[:2]}.{documento_limpo[2:5]}.{documento_limpo[5:8]}/{documento_limpo[8:12]}-{documento_limpo[12:]}"
    return documento_limpo

def consultar_ibge(cep):
    """Consulta o IBGE baseado no CEP usando ViaCEP"""
    try:
        resp = requests.get(f"https://viacep.com.br/ws/{cep}/json/", timeout=10)
        if resp.status_code == 200:
            dados = resp.json()
            return dados.get("ibge")
    except requests.RequestException: pass
    return None

# --- ROTAS DA APLICAÇÃO ---
@app.route('/')
def index():
    return render_template('index.html')

@app.route('/buscar_parceiro', methods=['POST'])
def buscar_parceiro():
    """Busca o parceiro pelo CNPJ/CPF digitado"""
    cnpj_cpf_limpo = limpar_numeros(request.json.get('documento', ''))
    if not cnpj_cpf_limpo: return jsonify({"encontrado": False})
    
    doc_formatado = formatar_cnpj_cpf(cnpj_cpf_limpo)
    
    conn = None
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT codigo, nome_abreviado FROM parceiros WHERE cnpj = ? OR cpf = ?", (doc_formatado, doc_formatado))
        row = cursor.fetchone()
        if row: return jsonify({"encontrado": True, "codigo": row[0], "nome": row[1]})
        return jsonify({"encontrado": False})
    except Exception as e:
        return jsonify({"erro": str(e)}), 500
    finally:
        if conn: conn.close()

@app.route('/buscar_produto', methods=['GET'])
def buscar_produto():
    """Busca produtos na produtos em tempo real (AJAX)"""
    termo = request.args.get('q', '').strip()
    if not termo or len(termo) < 2: return jsonify([])
    
    conn = None
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        # Busca tanto pelo código quanto pela descrição (limitado a 15 resultados para não travar)
        query = "SELECT TOP 15 codigo, descricao FROM produtos WHERE descricao LIKE ? OR codigo LIKE ?"
        cursor.execute(query, (f"%{termo}%", f"%{termo}%"))
        produtos = [{"produto_codigo": row[0], "descricao": row[1].strip() if row[1] else ""} for row in cursor.fetchall()]
        return jsonify(produtos)
    except Exception as e:
        return jsonify({"erro": str(e)}), 500
    finally:
        if conn: conn.close()

PROMPT_NFT = """
Extraia os dados desta Nota Fiscal (DANFE). As imagens/páginas enviadas são da MESMA nota.
REGRAS:
1. ZERO ALUCINAÇÃO: se um campo não estiver legível, retorne null em vez de chutar.
2. chave_acesso: os 44 números (apenas números).
3. cnpjs: apenas números (Remetente/emitente no topo, Destinatário no meio).
4. ceps: apenas números.
5. cfop: o PRIMEIRO código CFOP de 4 dígitos que encontrar na lista de produtos.
6. especie: ex.: VOLUME, VOLUMES, PALETE, PÇ. Fica no bloco "TRANSPORTADOR/VOLUMES TRANSPORTADOS".
7. quantidade: a quantidade total dos volumes (bloco TRANSPORTADOR). Apenas número.
8. peso_bruto: o peso bruto total em KG. Apenas número, use ponto para decimais.
9. valor_total: valor total da nota. Apenas número, use ponto para decimais.
10. data_emissao: formato YYYY-MM-DD HH:MM:SS (se não tiver hora, use 00:00:00).
11. descricao_produto: conte quantos produtos diferentes existem na nota. Se houver APENAS 1 produto,
    extraia a descrição exata dele. Se houver 2 OU MAIS produtos diferentes, retorne ESTRITAMENTE "DIVERSOS".
"""

ESQUEMA_NFT = ia.esquema({
    'chave_acesso': 'Chave de acesso, 44 dígitos, apenas números',
    'cnpj_remetente': 'CNPJ/CPF do emitente, apenas números',
    'cep_remetente': 'CEP do emitente, 8 dígitos',
    'cnpj_destinatario': 'CNPJ/CPF do destinatário, apenas números',
    'cep_destinatario': 'CEP do destinatário, 8 dígitos',
    'serie': 'Série da nota',
    'numero_nota': 'Número da nota',
    'data_emissao': 'YYYY-MM-DD HH:MM:SS',
    'cfop': 'Primeiro CFOP, 4 dígitos',
    'especie': 'Espécie dos volumes',
    'quantidade': 'Quantidade de volumes, apenas número',
    'peso_bruto': 'Peso bruto em kg, ponto como decimal',
    'valor_total': 'Valor total da nota, ponto como decimal',
    'descricao_produto': 'Descrição do produto único ou DIVERSOS',
})

REGRAS_NFT = {
    'chave_acesso': 'chave_nfe', 'cnpj_remetente': 'cpf_cnpj', 'cnpj_destinatario': 'cpf_cnpj',
    'cep_remetente': 'cep', 'cep_destinatario': 'cep', 'data_emissao': 'data_passada',
}


@app.route('/extrair_nft', methods=['POST'])
def extrair_nft():
    try:
        documentos = ia.ler_uploads(request.files.getlist('documento'))
    except ValueError as e:
        return jsonify({"erro": str(e)}), 400
    if not documentos:
        return jsonify({"erro": "Nenhum arquivo válido enviado"}), 400

    conn = None
    try:
        avisos = {}
        xmls = [d for d in documentos if d[1] == 'text/xml']
        if xmls:
            # XML da NF-e: dados exatos, sem custo de IA
            dados = nfe.ler_xml_nfe(xmls[0][0])
            dados['fonte'] = 'xml'
        else:
            dados = ia.extrair_json(documentos, PROMPT_NFT, ESQUEMA_NFT, rotulo='nft')
            dados['fonte'] = 'ia'
            # Chave lida de forma exata (texto do PDF ou código de barras) corrige a leitura da IA
            for conteudo, mime, _ in documentos:
                chave, origem = nfe.ler_chave(conteudo, mime)
                if chave:
                    avisos.update(nfe.conferir_com_chave(dados, chave, origem))
                    dados['chave_conferida'] = origem
                    break

        for campo, mensagem in ia.validar(dados, REGRAS_NFT).items():
            avisos.setdefault(campo, mensagem)
        dados['avisos'] = avisos

        conn = get_db_connection()
        cursor = conn.cursor()

        # 1. Buscar Parceiros
        for tipo in ['remetente', 'destinatario']:
            cnpj = limpar_numeros(dados.get(f'cnpj_{tipo}'))
            dados[f'codigo_{tipo}'] = None
            dados[f'nome_{tipo}'] = None
            if cnpj:
                doc_formatado = formatar_cnpj_cpf(cnpj)
                cursor.execute("SELECT codigo, nome_abreviado FROM parceiros WHERE cnpj = ? OR cpf = ?", (doc_formatado, doc_formatado))
                row = cursor.fetchone()
                if row:
                    dados[f'codigo_{tipo}'] = row[0]
                    dados[f'nome_{tipo}'] = row[1]

        # 2. Montar a linha (código do trecho do remetente + do destinatário)
        ibge_rem = consultar_ibge(limpar_numeros(dados.get('cep_remetente')))
        ibge_des = consultar_ibge(limpar_numeros(dados.get('cep_destinatario')))
        
        codigo_linha_rem, codigo_linha_des = "", ""
        if ibge_rem:
            cursor.execute("SELECT codigo_linha FROM municipios WHERE codigo_ibge = ?", (ibge_rem,))
            r = cursor.fetchone()
            if r and r[0]: codigo_linha_rem = r[0].strip()
            
        if ibge_des:
            cursor.execute("SELECT codigo_linha FROM municipios WHERE codigo_ibge = ?", (ibge_des,))
            r = cursor.fetchone()
            if r and r[0]: codigo_linha_des = r[0].strip()
            
        dados['linha_sugerida'] = f"{codigo_linha_rem}{codigo_linha_des}"
        
        # 3. Verifica se a linha existe na tabela de linhas
        dados['linha_existe'] = False
        if dados['linha_sugerida']:
            cursor.execute("SELECT codigo FROM linhas WHERE codigo = ?", (dados['linha_sugerida'],))
            if cursor.fetchone(): dados['linha_existe'] = True

        return jsonify(dados)

    except Exception as e:
        return jsonify({"erro": str(e)}), 500
    finally:
        if conn: conn.close()

# --- NOVAS ROTAS DO MÓDULO DE PRODUTO ---
@app.route('/grupos_produto', methods=['GET'])
def grupos_produto():
    conn = None
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT codigo, descricao FROM grupos_produto WHERE codigo > 0 ORDER BY descricao")
        grupos = [{"codigo": row[0], "descricao": row[1].strip() if row[1] else ""} for row in cursor.fetchall()]
        return jsonify(grupos)
    except Exception as e:
        return jsonify({"erro": str(e)}), 500
    finally:
        if conn: conn.close()

@app.route('/cadastrar_produto', methods=['POST'])
def cadastrar_produto():
    dados = request.json
    conn = None
    try:
        conn = get_db_connection()
        cursor = conn.cursor()

        # Calcula o próximo código de produto (convertendo para inteiro para garantir a soma correta)
        cursor.execute("SELECT ISNULL(MAX(CAST(codigo AS INT)), 0) FROM produtos")
        novo_produto_codigo = str(cursor.fetchone()[0] + 1)

        sql_insert = """
            INSERT INTO produtos (
                codigo, filial_id, descricao, especie, natureza, grupo_id, tipo_produto,
                incluido_em, atualizado_em, atualizado_por, empresa_id
            ) VALUES (
                ?, '1', UPPER(?), UPPER(?), UPPER(?), ?, ?,
                GETDATE(), GETDATE(), 'BOT_EXTRACAO2', '1'
            )
        """
        valores = (
            novo_produto_codigo, dados['descricao'], dados['especie'], dados['natureza'], 
            dados['grupo_id'], dados['tipo_produto']
        )

        cursor.execute(sql_insert, valores)
        conn.commit()
        return jsonify({"status": "sucesso", "codigo_gerado": novo_produto_codigo})
    except Exception as e:
        if conn: conn.rollback()
        return jsonify({"erro": str(e)}), 500
    finally:
        if conn: conn.close()

@app.route('/cadastrar_nft', methods=['POST'])
def cadastrar_nft():
    dados = request.json
    conn = None
    try:
        conn = get_db_connection()
        cursor = conn.cursor()

        cursor.execute("SELECT ISNULL(MAX(id), 0) FROM notas_fiscais")
        novo_id = cursor.fetchone()[0] + 1

        sql_insert = """
            INSERT INTO notas_fiscais (
                id, chave_acesso, filial_id, pagador_id, remetente_id, destinatario_id, linha, 
                serie, numero_nota, data_emissao, cfop, produto_codigo, especie, natureza, 
                quantidade, peso_kg, peso_calculado, valor_mercadoria, valor_mercadoria_seguro, ordem_compra, situacao,
                incluido_em, atualizado_em, atualizado_por
            ) VALUES (
                ?, ?, '1', ?, ?, ?, ?, 
                ?, ?, ?, ?, ?, ?, ?, 
                ?, ?, ?, ?, ?, ?, 'T', 
                GETDATE(), GETDATE(),
                'BOT_EXTRACAO2'
            )
        """
        valores = (
            novo_id, dados['chave_acesso'], dados['destinatario_id'], dados['remetente_id'], dados['destinatario_id'], 
            dados['linha'], dados['serie'], dados['numero_nota'], dados['data_emissao'], dados['cfop'], 
            dados['produto_codigo'], dados['especie'], dados['natureza'], dados['quantidade'], 
            dados['peso_kg'], dados['peso_calculado'], dados['valor_mercadoria'], dados['valor_mercadoria'], dados['ordem_compra']
        )

        cursor.execute(sql_insert, valores)
        conn.commit()
        return jsonify({"status": "sucesso", "codigo_gerado": str(novo_id), "mensagem": f"Sucesso! Nota Fiscal salva com o ID: {novo_id}"})
    except Exception as e:
        if conn: conn.rollback()
        return jsonify({"erro": str(e)}), 500
    finally:
        if conn: conn.close()

if __name__ == '__main__':
    # 0.0.0.0 para aceitar conexões da rede local; porta fixa na variável PORTA
    porta = int(os.environ.get('PORTA', 8081))
    try:
        from waitress import serve
    except ImportError:  # sem waitress instalado: servidor de desenvolvimento do Flask
        app.run(host='0.0.0.0', port=porta, debug=False)
    else:
        serve(app, host='0.0.0.0', port=porta, threads=8)
"""Padronização do que a IA devolve e gravação no formato das colunas do ERP (sem rede nem banco)."""
import io
import os
import sys
from datetime import date, datetime

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault('GOOGLE_PROJECT_ID', 'teste')

import app as aplicacao  # noqa: E402
import ia_extracao as ia  # noqa: E402
import normalizacao as nz  # noqa: E402


# --- normalizacao.py ----------------------------------------------------------------------------
@pytest.mark.parametrize('valor, esperado', [
    ('1980-03-05 00:00:00', date(1980, 3, 5)), ('05/03/1980', date(1980, 3, 5)),
    ('05.03.1980', date(1980, 3, 5)), ('05-03-1980', date(1980, 3, 5)), ('', None), (None, None), ('x', None),
])
def test_datas(valor, esperado):
    assert nz.data(valor) == esperado


def test_data_banco_nunca_texto_vazio():
    assert nz.data_banco('05/03/1980') == datetime(1980, 3, 5)
    assert nz.data_banco('') is None and nz.data_tela('1980-03-05 00:00:00') == '05/03/1980'


@pytest.mark.parametrize('valor, esperado', [
    ('12.345.678-X', '12345678X'), ('12345678x', '12345678X'), ('MG-12.345.678', '12345678'),
    ('1.234.567-8', '12345678'), ('', None),
])
def test_rg_mantem_x(valor, esperado):
    assert nz.rg(valor) == esperado


@pytest.mark.parametrize('valor, uf, esperado', [
    ('SSP SP', None, 'SSP/SP'), ('ssp-sp', None, 'SSP/SP'), ('SSP', 'SC', 'SSP/SC'), ('SSP/SP', None, 'SSP/SP'),
    ('DETRAN/SP', None, 'DETRAN'), ('SESP', 'PR', 'SESP'), ('IFP/RJ', None, 'IFP/RJ'), ('', None, None),
    ('SJS/II', None, 'SJS/II'),
])
def test_orgao_expedidor_cabe_em_6(valor, uf, esperado):
    resultado = nz.orgao_expedidor(valor, uf)
    assert resultado == esperado and (resultado is None or len(resultado) <= 6)


def test_categoria_sem_acc():
    assert nz.categoria_cnh('A E') == 'AE' and nz.categoria_cnh('ACC') is None and 'ACC' not in aplicacao.CATEGORIAS_CNH


@pytest.mark.parametrize('valor, esperado', [
    ('45,00', 45000), ('45.00', 45000), ('45', 45000), ('45 t', 45000), ('45.000', 45000), ('45000', 45000),
    ('45.000 kg', 45000), ('4,5', 4500), ('', None), (None, None), ('0', None),
])
def test_peso_kg(valor, esperado):
    assert nz.peso_kg(valor) == esperado


def test_peso_t():
    assert nz.peso_t('74,00') == 74.0 and nz.peso_t('74000') == 74.0 and nz.peso_t(None) is None


@pytest.mark.parametrize('nome, esperado', [
    ('MARIA DE SOUZA', 'MARIA SOUZA'), ('JOSE DA SILVA DOS SANTOS', 'JOSE SILVA'), ('FULANO', 'FULANO'),
    ('MAXIMILIANO BARTOLOMEU', 'MAXIMILIANO'),
])
def test_nome_abreviado_cabe_em_20(nome, esperado):
    assert nz.nome_abreviado(nome) == esperado


@pytest.mark.parametrize('municipio, uf, esperado', [
    ('SAO PAULO/SP', None, ('SAO PAULO', 'SP')), ('São Paulo - SP', 'SP', ('São Paulo', 'SP')),
    ('CAMPINAS SP', None, ('CAMPINAS', 'SP')), ('BALNEARIO CAMBORIU', 'SC', ('BALNEARIO CAMBORIU', 'SC')),
    ('Campinas / sp', None, ('Campinas', 'SP')),
])
def test_separar_municipio_uf(municipio, uf, esperado):
    assert nz.separar_municipio_uf(municipio, uf) == esperado


def test_documentos():
    assert nz.tipo_pessoa('529.982.247-25') == 'F' and nz.tipo_pessoa('12.ABC.345/01DE-35') == 'J'
    assert nz.formatar_cpf_cnpj('12ABC34501DE35') == '12.ABC.345/01DE-35'
    assert nz.placa('abc1d23') == 'ABC-1D23' and nz.chassi('9BWZZZ377VTOO4251') == '9BWZZZ377VT004251'
    assert nz.inteiro('S/N') is None and nz.inteiro('123A') == 123


# --- município / IBGE ---------------------------------------------------------------------------
LISTA_SP = {aplicacao.chave_municipio(n): (c, n) for c, n in [
    ('3550308', 'São Paulo'), ('3530805', 'Mogi Mirim'), ('3545803', "Santa Bárbara d'Oeste"),
    ('3515004', 'Embu das Artes'), ('3509502', 'Campinas')]}


@pytest.mark.parametrize('municipio, codigo', [
    ('SAO PAULO/SP', '3550308'), ('São Paulo - SP', '3550308'), ('MOGI-MIRIM', '3530805'),
    ('STA BARBARA D OESTE', '3545803'), ("SANTA BARBARA D'OESTE", '3545803'), ('EMBU', '3515004'),
    ('SANTA BARBARA DOESTE', '3545803'), ('S. PAULO', '3550308'), ('Cidade Inexistente', None),
])
def test_localizar_municipio_por_nome(monkeypatch, municipio, codigo):
    monkeypatch.setattr(aplicacao, '_municipios_da_uf', lambda uf: LISTA_SP)
    achado = aplicacao.localizar_municipio(municipio, 'SP')
    assert (achado and achado['codigo_ibge']) == codigo


def test_localizar_municipio_pelo_cep_primeiro(monkeypatch):
    monkeypatch.setattr(aplicacao, '_municipio_do_cep',
                        lambda cep: {'codigo_ibge': '3509502', 'municipio': 'Campinas', 'uf': 'SP'})
    monkeypatch.setattr(aplicacao, '_municipios_da_uf', lambda uf: pytest.fail('não devia buscar por nome'))
    assert aplicacao.localizar_municipio('nome errado', 'SP', '13010-000')['codigo_ibge'] == '3509502'


# --- extração + gravação ------------------------------------------------------------------------
class CursorGravador:
    def __init__(self):
        self.comandos = []

    def execute(self, sql, params=()):
        self.comandos.append((sql, params))

    def fetchone(self):
        sql = self.comandos[-1][0]
        if 'municipios' in sql:
            return (123, 'SAO PAULO')
        if 'MAX(' in sql:
            return (10,)
        return None


class ConexaoGravadora:
    def __init__(self):
        self.cur = CursorGravador()

    def cursor(self):
        return self.cur

    def commit(self):
        pass

    def rollback(self):
        pass

    def close(self):
        pass


@pytest.fixture
def banco(monkeypatch):
    conexao = ConexaoGravadora()
    monkeypatch.setattr(aplicacao, 'get_db_connection', lambda: conexao)
    monkeypatch.setattr(aplicacao, 'localizar_municipio', lambda municipio, uf, cep=None: (
        {'codigo_ibge': '3550308', 'municipio': 'São Paulo', 'uf': 'SP'} if municipio else None))
    return conexao


def insert(conexao, tabela):
    sql, params = next(c for c in conexao.cur.comandos if f'INSERT INTO {tabela}' in c[0])
    colunas = [c.strip() for c in sql.split('(')[1].split(')')[0].split(',')]
    marcas = [v.strip() for v in sql.split('VALUES (')[1].rsplit(')', 1)[0].split(',')]
    assert len(colunas) == len(marcas)
    params = iter(params)
    return {col: next(params) for col, marca in zip(colunas, marcas) if '?' in marca}


def test_extrair_veiculo_calcula_pesos(banco, monkeypatch):
    monkeypatch.setattr(ia, 'extrair_json', lambda *a, **k: {
        'placa': 'abc1d23', 'pbt': '45,00', 'capacidade': '30,00', 'cmt': '74,00', 'numero_crv': '0123456789-01',
        'municipio': 'SAO PAULO SP', 'uf': None, 'eixos': '3 eixos'})
    resposta = aplicacao.app.test_client().post(
        '/extrair_veiculo', data={'documento': (io.BytesIO(b'%PDF-1.4'), 'crlv.pdf', 'application/pdf')})
    dados = resposta.get_json()
    assert (dados['pbt_kg'], dados['lotacao_kg'], dados['tara_kg'], dados['cmt_t']) == (45000, 30000, 15000, 74.0)
    assert dados['placa'] == 'ABC-1D23' and dados['numero_crv'] == '012345678901' and dados['eixos'] == '3'
    assert 'tara_kg' not in dados['avisos'] and dados['codigo_ibge'] == '3550308'


def test_extrair_veiculo_sem_capacidade_pede_tara(banco, monkeypatch):
    monkeypatch.setattr(ia, 'extrair_json', lambda *a, **k: {'pbt': '23', 'capacidade': None})
    dados = aplicacao.app.test_client().post(
        '/extrair_veiculo', data={'documento': (io.BytesIO(b'%PDF-1.4'), 'crlv.pdf', 'application/pdf')}).get_json()
    assert dados['pbt_kg'] == 23000 and dados['tara_kg'] is None and 'tara_kg' in dados['avisos']


def test_extrair_veiculo_pbt_menor_que_capacidade_avisa(banco, monkeypatch):
    # Caso visto em produção (CRLV de semirreboque): PBT impresso 0.4 t e capacidade 27.0 t
    monkeypatch.setattr(ia, 'extrair_json', lambda *a, **k: {'pbt': '0.4', 'capacidade': '27.0'})
    dados = aplicacao.app.test_client().post(
        '/extrair_veiculo', data={'documento': (io.BytesIO(b'%PDF-1.4'), 'crlv.pdf', 'application/pdf')}).get_json()
    assert (dados['pbt_kg'], dados['lotacao_kg'], dados['tara_kg']) == (400, 27000, None)
    assert 'menor que a capacidade' in dados['avisos']['tara_kg'] and 'pbt_kg' in dados['avisos']


VEICULO = {'placa': 'ABC-1D23', 'chassi': '9BWZZZ377VT004251', 'eixos': '3', 'peso_bruto_kg': '45.000',
           'tara_kg': '15000', 'lotacao_kg': '30000', 'cmt_t': '74,00', 'numero_crv': '012345678901', 'codigo_ibge': '3550308',
           'ano_fabricacao': '2019', 'ano_modelo': '2020', 'tipo_veiculo': '7', 'cor': 'BRANCA', 'renavam': '00639884962'}


def test_cadastrar_veiculo_grava_pesos_separados(banco):
    resposta = aplicacao.app.test_client().post('/cadastrar_veiculo', json=VEICULO)
    assert resposta.status_code == 200, resposta.get_json()
    v = insert(banco, 'veiculos')
    assert (v['peso_bruto_kg'], v['tara_kg'], v['lotacao_kg'], v['cmt_t']) == (45000, 15000, 30000, 74.0)
    assert v['numero_crv'] == 12345678901 and v['codigo'] == 'ABC1D23' and v['ano_fabricacao'] == 2019 and v['eixos'] == 3


def test_cadastrar_veiculo_recusa_pesos_que_nao_somam(banco):
    resposta = aplicacao.app.test_client().post('/cadastrar_veiculo', json=dict(VEICULO, tara_kg='20000'))
    assert resposta.status_code == 400 and 'PBT' in resposta.get_json()['erro']
    resposta = aplicacao.app.test_client().post('/cadastrar_veiculo', json=dict(VEICULO, tara_kg=''))
    assert resposta.status_code == 400 and 'tara' in resposta.get_json()['erro']


def test_extrair_motorista_nao_copia_data_da_cnh(banco, monkeypatch):
    monkeypatch.setattr(aplicacao, 'consultar_ibge', lambda municipio, uf, cep=None: None)
    monkeypatch.setattr(ia, 'extrair_json', lambda *a, **k: {
        'nome_completo': 'FULANO', 'rg_numero': '12.345.678-X', 'rg_orgao_expedidor': 'SSP', 'uf_rg': 'SP',
        'rg_data_emissao': None, 'data_emissao_cnh': '2020-01-10 00:00:00', 'cnh_categoria': 'ACC'})
    dados = aplicacao.app.test_client().post(
        '/extrair_motorista', data={'documento': (io.BytesIO(b'%PDF-1.4'), 'cnh.pdf', 'application/pdf')}).get_json()
    assert dados['rg_numero'] == '12345678X' and dados['rg_orgao_expedidor'] == 'SSP/SP'
    assert dados['rg_data_emissao'] is None and 'rg_data_emissao' in dados['avisos']
    assert dados['data_emissao_cnh'] == '10/01/2020' and dados['cnh_categoria'] is None


def test_cadastrar_motorista_tamanhos_e_datas(banco):
    resposta = aplicacao.app.test_client().post('/cadastrar_motorista', json={
        'nome': 'MAXIMILIANO BARTOLOMEU DE SOUZA', 'cpf': '52998224725', 'rg_numero': '12.345.678-X',
        'rg_orgao': 'DETRAN/SP', 'data_nascimento': '05/03/1980', 'rg_emissao': '', 'cnh_data': '2020-01-10 00:00:00',
        'cnh_validade': '10/01/2030', 'cnh_categoria': 'A E', 'logradouro': 'R' * 70, 'bairro': 'B' * 50, 'numero': 'S/N',
        'tipo_logradouro': 'RUA', 'veiculo_fixo': 'N', 'IBGE_END': '3550308'})
    assert resposta.status_code == 200, resposta.get_json()
    m = insert(banco, 'motoristas')
    assert m['nome_abreviado'] == 'MAXIMILIANO' and m['rg_numero'] == '12345678X' and m['rg_orgao'] == 'DETRAN'
    assert m['data_nascimento'] == datetime(1980, 3, 5) and m['rg_emissao'] is None and m['cnh_validade'] == datetime(2030, 1, 10)
    assert m['cnh_categoria'] == 'AE' and len(m['logradouro']) == 40 and len(m['bairro']) == 30 and m['numero'] is None
    assert m['cpf'] == '529.982.247-25'


def test_extrair_parceiro_nome_fantasia_com_nome_oficial(banco, monkeypatch):
    monkeypatch.setattr(ia, 'extrair_json', lambda *a, **k: {
        'razao_social': 'FULANO', 'municipio': 'S. PAULO/SP', 'cpf_cnpj': '529.982.247-25'})
    dados = aplicacao.app.test_client().post(
        '/extrair_parceiro', data={'documento': (io.BytesIO(b'%PDF-1.4'), 'cnh.pdf', 'application/pdf')}).get_json()
    assert dados['nome_fantasia'] == 'FULANO - São Paulo' and dados['tipo_pessoa'] == 'F'


def test_cadastrar_motorista_pj_nao_corta_cnpj(banco):
    resposta = aplicacao.app.test_client().post('/cadastrar_motorista', json={
        'nome': 'EMPRESA', 'cpf': '11.222.333/0001-81', 'veiculo_fixo': 'N', 'IBGE_END': '3550308'})
    assert resposta.status_code == 200 and insert(banco, 'motoristas')['cpf'] == '11222333000181'


def test_cadastrar_parceiro_cpf_com_mascara_e_cidade_sem_repetir(banco):
    resposta = aplicacao.app.test_client().post('/cadastrar_parceiro', json={
        'razao_social': 'Fulano de Tal', 'nome_abreviado': 'FULANO - São Paulo', 'tipo_pessoa': 'F', 'CPF_CNPJ_LIDO': '529.982.247-25',
        'cep': '01001000', 'data_nascimento': '05/03/1980', 'codigo_ibge': '3550308', 'numero': '12-A', 'autonomo': '2'})
    assert resposta.status_code == 200, resposta.get_json()
    p = insert(banco, 'parceiros')
    assert p['cpf'] == '529.982.247-25' and p['cnpj'] is None and p['tipo_pessoa'] == 'F'
    assert p['nome_abreviado'] == 'FULANO - São Paulo' and p['data_nascimento'] == datetime(1980, 3, 5) and p['numero'] == 12
    assert p['cep'] == '01.001-000'


# --- ia_extracao.py: espera limitada e falha registrada -----------------------------------------
def test_timeout_vira_mensagem_clara_e_fica_no_log(tmp_path, monkeypatch):
    import httpx

    class ModelosTravados:
        def generate_content(self, **kwargs):
            raise httpx.ReadTimeout('The read operation timed out')

    class ClienteTravado:
        models = ModelosTravados()

    ia.configurar(str(tmp_path))
    monkeypatch.setattr(ia, '_obter_cliente', lambda: ClienteTravado())
    with pytest.raises(RuntimeError, match='não respondeu em 60 s'):
        ia.extrair_json([(b'%PDF-teste-timeout', 'application/pdf')], 'p', ia.esquema({'a': 'x'}), rotulo='veiculo')
    linhas = (tmp_path / 'uso_ia.log').read_text(encoding='utf-8').splitlines()
    assert linhas[-1].split(';')[3] == 'erro:ReadTimeout'

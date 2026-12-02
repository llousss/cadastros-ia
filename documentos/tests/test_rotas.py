"""Testes sem rede: a IA, o IBGE e o banco são substituídos por dublês."""
import io
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault('GOOGLE_PROJECT_ID', 'teste')

import app as aplicacao  # noqa: E402
import ia_extracao as ia  # noqa: E402


class CursorFalso:
    def execute(self, sql, params):
        pass

    def fetchone(self):
        return None


class ConexaoFalsa:
    def cursor(self):
        return CursorFalso()

    def close(self):
        pass


@pytest.fixture
def cliente(monkeypatch):
    monkeypatch.setattr(aplicacao, 'get_db_connection', lambda: ConexaoFalsa())
    monkeypatch.setattr(aplicacao, 'consultar_ibge', lambda municipio, uf, cep=None: '4205407' if municipio else None)
    monkeypatch.setattr(aplicacao, 'localizar_municipio', lambda municipio, uf, cep=None: (
        {'codigo_ibge': '4205407', 'municipio': municipio, 'uf': uf} if municipio else None))
    return aplicacao.app.test_client()


def ia_devolve(monkeypatch, dados, esperado_rotulo):
    def falso(documentos, prompt, schema, rotulo):
        assert rotulo == esperado_rotulo and documentos and schema['type'] == 'OBJECT'
        assert 'ESTRUTURA DE SAÍDA' not in prompt  # formato agora vem do response_schema
        return dict(dados)
    monkeypatch.setattr(ia, 'extrair_json', falso)


def enviar(cliente, rota, *arquivos):
    return cliente.post(rota, data={'documento': [(io.BytesIO(b'%PDF-1.4'), nome, 'application/pdf')
                                                  for nome in arquivos]})


def test_parceiro_valida_cpf_e_cnh(cliente, monkeypatch):
    ia_devolve(monkeypatch, {'razao_social': 'FULANO DE TAL', 'municipio': 'Florianópolis', 'uf': 'SC',
                             'cpf_cnpj': '52998224724', 'cnh_validade': '2020-01-01 00:00:00'}, 'parceiro')
    dados = enviar(cliente, '/extrair_parceiro', 'cnh.pdf', 'rg.pdf').get_json()
    assert set(dados['avisos']) == {'cpf_cnpj', 'cnh_validade'}
    assert dados['nome_fantasia'] == 'FULANO DE TAL - Florianópolis' and dados['codigo_ibge'] == '4205407'


def test_veiculo_valida_placa_renavam_chassi(cliente, monkeypatch):
    ia_devolve(monkeypatch, {'placa': 'ABC-1D23', 'chassi': '9BWZZZ377VT004251', 'renavam': '12345678901',
                             'cpf_cnpj_proprietario': '11222333000181', 'ano_fabricacao': '2019'}, 'veiculo')
    dados = enviar(cliente, '/extrair_veiculo', 'crlv.pdf').get_json()
    assert set(dados['avisos']) == {'renavam', 'tara_kg'}  # sem PBT/capacidade a tara fica para preencher
    assert dados['proprietario_encontrado'] is False


def test_motorista_sem_avisos_quando_tudo_confere(cliente, monkeypatch):
    ia_devolve(monkeypatch, {'nome_completo': 'FULANO', 'cpf': '529.982.247-25', 'cep': '01310100',
                             'data_nascimento': '1980-05-10 00:00:00', 'cnh_validade': '2099-01-01 00:00:00',
                             'municipio_end': 'X', 'uf_end': 'SC'}, 'motorista')
    dados = enviar(cliente, '/extrair_motorista', 'cnh.pdf').get_json()
    assert dados['avisos'] == {} and dados['ibge_end'] == '4205407'


def test_sem_arquivo_ou_tipo_invalido_da_400(cliente):
    assert cliente.post('/extrair_veiculo', data={}).status_code == 400
    resposta = cliente.post('/extrair_motorista', data={'documento': (io.BytesIO(b'x'), 'a.docx', 'application/msword')})
    assert resposta.status_code == 400 and 'não suportado' in resposta.get_json()['erro']


def test_renavam_pis():
    assert ia.renavam_valido('00639884962') == (sum(int(x) * p for x, p in zip('0063988496', [3, 2, 9, 8, 7, 6, 5, 4, 3, 2])) * 10 % 11 % 10 == 2)
    assert not ia.pis_valido('11111111111')

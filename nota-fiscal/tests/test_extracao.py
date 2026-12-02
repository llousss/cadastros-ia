"""Testes sem rede: a IA e o banco são substituídos por dublês."""
import io
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault('GOOGLE_PROJECT_ID', 'teste')

import app as aplicacao  # noqa: E402
import ia_extracao as ia  # noqa: E402
import nfe  # noqa: E402


def dv_chave(base43):
    """Cálculo independente do DV (módulo 11, pesos 2..9 da direita para a esquerda)."""
    pesos = [2, 3, 4, 5, 6, 7, 8, 9] * 6
    soma = sum(int(c) * p for c, p in zip(reversed(base43), pesos))
    resto = soma % 11
    return '0' if resto < 2 else str(11 - resto)


# SP, 2024-01, CNPJ 11.222.333/0001-81, modelo 55, série 1, número 1234
BASE = '35' + '2401' + '11222333000181' + '55' + '001' + '000001234' + '1' + '00001234'
CHAVE = BASE + dv_chave(BASE)


def pdf_com_texto(texto):
    """PDF mínimo com uma linha de texto (camada de texto, como um DANFE digital)."""
    stream = f'BT /F1 9 Tf 20 400 Td ({texto}) Tj ET'.encode('latin-1')
    objetos = [
        b'<< /Type /Catalog /Pages 2 0 R >>',
        b'<< /Type /Pages /Kids [3 0 R] /Count 1 >>',
        b'<< /Type /Page /Parent 2 0 R /MediaBox [0 0 600 800] /Contents 4 0 R '
        b'/Resources << /Font << /F1 5 0 R >> >> >>',
        b'<< /Length %d >>\nstream\n' % len(stream) + stream + b'\nendstream',
        b'<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>',
    ]
    saida, posicoes = io.BytesIO(), []
    saida.write(b'%PDF-1.4\n')
    for i, obj in enumerate(objetos, 1):
        posicoes.append(saida.tell())
        saida.write(b'%d 0 obj\n' % i + obj + b'\nendobj\n')
    xref = saida.tell()
    saida.write(b'xref\n0 %d\n0000000000 65535 f \n' % (len(objetos) + 1))
    for pos in posicoes:
        saida.write(b'%010d 00000 n \n' % pos)
    saida.write(b'trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n' % (len(objetos) + 1, xref))
    return saida.getvalue()


# ---------------------------------------------------------------- validações
def test_cpf_cnpj():
    assert ia.cpf_valido('529.982.247-25')
    assert not ia.cpf_valido('529.982.247-24')
    assert not ia.cpf_valido('111.111.111-11')
    assert ia.cnpj_valido('11.222.333/0001-81')
    assert not ia.cnpj_valido('11.222.333/0001-80')


def test_cnpj_alfanumerico():
    base = '12ABC34501DE'
    valores = [ord(c) - 48 for c in base]
    r1 = sum(v * p for v, p in zip(valores, [5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2])) % 11
    d1 = 0 if r1 < 2 else 11 - r1
    r2 = sum(v * p for v, p in zip(valores + [d1], [6, 5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2])) % 11
    d2 = 0 if r2 < 2 else 11 - r2
    assert f'{base}{d1}{d2}' == '12ABC34501DE35'  # exemplo publicado pela Receita Federal
    assert ia.cnpj_valido('12.ABC.345/01DE-35')
    assert not ia.cnpj_valido('12.ABC.345/01DE-36')


def test_chave_nfe_e_decomposicao():
    assert ia.chave_nfe_valida(CHAVE)
    assert nfe.chave_plausivel(CHAVE)
    errada = CHAVE[:-1] + str((int(CHAVE[-1]) + 1) % 10)
    assert not ia.chave_nfe_valida(errada)
    partes = ia.decompor_chave(CHAVE)
    assert partes['cnpj_emitente'] == '11222333000181'
    assert (partes['serie'], partes['numero'], partes['ano'], partes['mes']) == ('1', '1234', 2024, 1)


def test_validar_gera_avisos_so_para_o_que_esta_errado():
    avisos = ia.validar({'cpf': '52998224725', 'cnpj': '11222333000180', 'cep': '123',
                         'validade': '2001-01-01 00:00:00', 'vazio': None},
                        {'cpf': 'cpf', 'cnpj': 'cpf_cnpj', 'cep': 'cep', 'validade': 'validade_cnh', 'vazio': 'cpf'})
    assert set(avisos) == {'cnpj', 'cep', 'validade'}
    assert 'vencida' in avisos['validade']


def test_placa_chassi():
    assert ia.placa_valida('ABC-1234') and ia.placa_valida('ABC1D23')
    assert not ia.placa_valida('AB-12345')
    assert ia.chassi_valido('9BWZZZ377VT004251')
    assert not ia.chassi_valido('9BWZZZ377VT00425I')


# ---------------------------------------------------------------- NF-e sem IA
XML = f'''<?xml version="1.0" encoding="UTF-8"?>
<nfeProc xmlns="http://www.portalfiscal.inf.br/nfe" versao="4.00"><NFe><infNFe Id="NFe{CHAVE}" versao="4.00">
<ide><serie>1</serie><nNF>1234</nNF><dhEmi>2024-01-15T10:30:00-03:00</dhEmi></ide>
<emit><CNPJ>11222333000181</CNPJ><enderEmit><CEP>01001000</CEP></enderEmit></emit>
<dest><CPF>52998224725</CPF><enderDest><CEP>01310100</CEP></enderDest></dest>
<det nItem="1"><prod><xProd>CIMENTO CP II</xProd><CFOP>5102</CFOP></prod></det>
<det nItem="2"><prod><xProd>CIMENTO CP II</xProd><CFOP>5102</CFOP></prod></det>
<total><ICMSTot><vNF>1500.50</vNF></ICMSTot></total>
<transp><vol><qVol>10</qVol><esp>SACOS</esp><pesoB>500.000</pesoB></vol><vol><qVol>2</qVol><pesoB>20.5</pesoB></vol></transp>
</infNFe></NFe></nfeProc>'''.encode('utf-8')


def test_ler_xml_nfe():
    dados = nfe.ler_xml_nfe(XML)
    assert dados == {
        'chave_acesso': CHAVE, 'cnpj_remetente': '11222333000181', 'cep_remetente': '01001000',
        'cnpj_destinatario': '52998224725', 'cep_destinatario': '01310100', 'serie': '1',
        'numero_nota': '1234', 'data_emissao': '2024-01-15 10:30:00', 'cfop': '5102',
        'especie': 'SACOS', 'quantidade': '12', 'peso_bruto': '520.5', 'valor_total': '1500.50',
        'descricao_produto': 'CIMENTO CP II',
    }


def test_chave_no_texto_do_pdf():
    agrupada = ' '.join(CHAVE[i:i + 4] for i in range(0, 44, 4))
    chave, origem = nfe.ler_chave(pdf_com_texto(f'CHAVE DE ACESSO NF-E {agrupada}'), 'application/pdf')
    assert (chave, origem) == (CHAVE, 'texto do PDF')


def test_chave_no_codigo_de_barras_de_foto_e_de_pdf_escaneado():
    zxingcpp = pytest.importorskip('zxingcpp')
    from PIL import Image
    codigo = zxingcpp.create_barcode(CHAVE, zxingcpp.BarcodeFormat.Code128).to_image(scale=3, add_quiet_zones=True)
    visao = memoryview(codigo)
    imagem = Image.frombytes('L', (visao.shape[1], visao.shape[0]), bytes(visao))
    png, pdf = io.BytesIO(), io.BytesIO()
    imagem.save(png, 'PNG')
    imagem.convert('RGB').save(pdf, 'PDF')  # PDF sem camada de texto, como um scan
    assert nfe.ler_chave(png.getvalue(), 'image/png') == (CHAVE, 'código de barras')
    assert nfe.ler_chave(pdf.getvalue(), 'application/pdf') == (CHAVE, 'código de barras')


def test_arquivo_corrompido_nao_derruba_a_leitura():
    assert nfe.ler_chave(b'%PDF-1.4 lixo', 'application/pdf') == (None, None)
    assert nfe.ler_chave(b'nao-e-imagem', 'image/jpeg') == (None, None)


def test_conferir_com_chave_corrige_o_que_a_ia_errou():
    dados = {'chave_acesso': CHAVE[:-1] + '0', 'cnpj_remetente': '11222333000181',
             'serie': '001', 'numero_nota': '1243', 'data_emissao': '2024-02-01 00:00:00'}
    avisos = nfe.conferir_com_chave(dados, CHAVE, 'código de barras')
    assert dados['chave_acesso'] == CHAVE and dados['numero_nota'] == '1234' and dados['serie'] == '001'
    assert set(avisos) == {'chave_acesso', 'numero_nota', 'data_emissao'}


# ---------------------------------------------------------------- rota /extrair_nft
class CursorFalso:
    def execute(self, sql, params):
        self.sql = sql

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
    monkeypatch.setattr(aplicacao, 'consultar_ibge', lambda cep: None)
    return aplicacao.app.test_client()


def test_rota_com_xml_nao_chama_ia(cliente, monkeypatch):
    def proibido(*args, **kwargs):
        raise AssertionError('não deveria chamar a IA')
    monkeypatch.setattr(ia, 'extrair_json', proibido)
    resposta = cliente.post('/extrair_nft', data={'documento': (io.BytesIO(XML), 'nota.xml', 'text/xml')})
    dados = resposta.get_json()
    assert resposta.status_code == 200 and dados['fonte'] == 'xml'
    assert dados['chave_acesso'] == CHAVE and dados['avisos'] == {}


def test_rota_com_pdf_usa_ia_e_confere_chave(cliente, monkeypatch):
    monkeypatch.setattr(ia, 'extrair_json', lambda docs, prompt, schema, rotulo: {
        'chave_acesso': None, 'cnpj_remetente': '11222333000181', 'cnpj_destinatario': '11222333000180',
        'serie': '1', 'numero_nota': '1284', 'data_emissao': '2024-01-15 00:00:00'})
    agrupada = ' '.join(CHAVE[i:i + 4] for i in range(0, 44, 4))
    pdf = pdf_com_texto(agrupada)
    resposta = cliente.post('/extrair_nft', data={'documento': (io.BytesIO(pdf), 'danfe.pdf', 'application/pdf')})
    dados = resposta.get_json()
    assert resposta.status_code == 200 and dados['fonte'] == 'ia'
    assert dados['chave_acesso'] == CHAVE and dados['numero_nota'] == '1234'
    assert dados['chave_conferida'] == 'texto do PDF'
    assert set(dados['avisos']) == {'numero_nota', 'cnpj_destinatario'}


def test_rota_recusa_tipo_nao_suportado(cliente):
    resposta = cliente.post('/extrair_nft', data={'documento': (io.BytesIO(b'x'), 'planilha.xlsx', 'application/vnd.ms-excel')})
    assert resposta.status_code == 400 and 'não suportado' in resposta.get_json()['erro']


def test_extrair_json_usa_cache_e_schema(monkeypatch, tmp_path):
    chamadas = []

    class Resposta:
        text = '{"campo": "valor"}'
        usage_metadata = type('U', (), {'prompt_token_count': 10, 'candidates_token_count': 5,
                                        'thoughts_token_count': 0})()
        candidates = []

    class Modelos:
        def generate_content(self, model, contents, config):
            chamadas.append(config)
            return Resposta()

    monkeypatch.setattr(ia, '_obter_cliente', lambda: type('C', (), {'models': Modelos()})())
    ia.configurar(str(tmp_path))
    esquema = ia.esquema({'campo': 'um campo'})
    doc = [(b'conteudo-unico-do-teste', 'application/pdf', 'a.pdf')]
    assert ia.extrair_json(doc, 'prompt', esquema) == {'campo': 'valor'}
    assert ia.extrair_json(doc, 'prompt', esquema) == {'campo': 'valor'}
    assert len(chamadas) == 1  # a segunda veio do cache
    assert chamadas[0].temperature == 0 and chamadas[0].response_schema is not None
    linhas = (tmp_path / 'uso_ia.log').read_text(encoding='utf-8').splitlines()
    assert len(linhas) == 3 and linhas[1].split(';')[3:6] == ['api', '10', '5'] and ';cache;' in linhas[2]

"""configuracao.carregar(): precedência processo > .env local > empresa.env comum.

Mesmo arquivo em documentos/ e nota-fiscal/ (como o configuracao.py).
"""
import logging
import os
import sys
from unittest import mock

import pytest
from dotenv import load_dotenv

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import configuracao  # noqa: E402

CRED = configuracao.CHAVE_CREDENCIAIS


@pytest.fixture(autouse=True)
def ambiente():
    """os.environ volta como estava; sem EMPRESA_ENV nem credenciais herdadas da máquina."""
    with mock.patch.dict(os.environ):
        for chave in ('EMPRESA_ENV', CRED):
            os.environ.pop(chave, None)
        yield


@pytest.fixture
def erp_web(tmp_path):
    """Estrutura do ERP web: comum\\empresa.env e a pasta da versão logo abaixo."""
    comum = tmp_path / 'comum'
    versao = comum / 'nft-erp-web-20260925-abc1234'
    versao.mkdir(parents=True)
    return comum, versao


def escrever(pasta, nome, texto):
    pasta.mkdir(parents=True, exist_ok=True)
    (pasta / nome).write_text(texto, encoding='utf-8')
    return str(pasta / nome)


def test_precedencia_processo_local_comum(erp_web):
    comum, versao = erp_web
    arq_comum = escrever(comum, 'empresa.env', 'CFG_A=comum\nCFG_B=comum\nCFG_C=comum\n')
    arq_local = escrever(versao, '.env', 'CFG_B=local\nCFG_C=local\n')
    os.environ['CFG_C'] = 'processo'

    usados = configuracao.carregar(str(versao))

    assert usados == [arq_local, arq_comum]
    assert (os.environ['CFG_A'], os.environ['CFG_B'], os.environ['CFG_C']) == ('comum', 'local', 'processo')


def test_chave_vazia_no_local_conta_como_definida(erp_web):
    comum, versao = erp_web
    escrever(comum, 'empresa.env', 'CFG_VAZIA=comum\nCFG_SEM_IGUAL=comum\n')
    escrever(versao, '.env', 'CFG_VAZIA=\nCFG_SEM_IGUAL\n')

    configuracao.carregar(str(versao))

    assert os.environ['CFG_VAZIA'] == ''
    assert os.environ['CFG_SEM_IGUAL'] == 'comum'  # linha sem "=" é ignorada, como no load_dotenv


def test_busca_ate_niveis_e_para_no_primeiro(tmp_path):
    base = tmp_path / 'n3' / 'n2' / 'n1' / 'versao'
    base.mkdir(parents=True)
    longe = escrever(tmp_path, 'empresa.env', 'CFG_X=longe\n')  # 4 níveis acima

    assert configuracao.procurar_comum(str(base), niveis=3) is None
    assert configuracao.procurar_comum(str(base), niveis=4) == longe

    tres = escrever(tmp_path / 'n3', 'empresa.env', 'CFG_X=tres\n')
    assert configuracao.procurar_comum(str(base), niveis=3) == tres

    perto = escrever(tmp_path / 'n3' / 'n2' / 'n1', 'empresa.env', 'CFG_X=perto\n')
    assert configuracao.carregar(str(base)) == [perto]
    assert os.environ['CFG_X'] == 'perto'

    na_propria = escrever(base, 'empresa.env', 'CFG_X=propria\n')
    assert configuracao.procurar_comum(str(base), niveis=0) == na_propria


def test_busca_para_na_raiz_do_drive(tmp_path, monkeypatch):
    base = tmp_path / 'a' / 'b'
    base.mkdir(parents=True)
    vistos = []
    original = os.path.isfile

    def isfile(caminho):
        vistos.append(caminho)
        return original(caminho) and not caminho.endswith('empresa.env')

    monkeypatch.setattr(configuracao.os.path, 'isfile', isfile)
    assert configuracao.procurar_comum(str(base), niveis=500) is None

    raiz = os.path.splitdrive(str(base))[0] + os.sep
    assert vistos[-1] == os.path.join(raiz, 'empresa.env')
    assert len(vistos) == len(set(vistos)) < 500


def test_empresa_env_aponta_o_arquivo_e_desliga_a_busca(erp_web, tmp_path):
    comum, versao = erp_web
    escrever(comum, 'empresa.env', 'CFG_Y=da_busca\n')
    outro = escrever(tmp_path / 'outro', 'teste.env', 'CFG_Y=explicito\n')
    os.environ['EMPRESA_ENV'] = outro

    assert configuracao.carregar(str(versao)) == [outro]
    assert os.environ['CFG_Y'] == 'explicito'


def test_empresa_env_relativo_e_inexistente(erp_web, caplog):
    comum, versao = erp_web
    escrever(comum, 'empresa.env', 'CFG_Y=da_busca\n')
    os.environ['EMPRESA_ENV'] = os.path.join('..', 'empresa.env')
    assert configuracao.procurar_comum(str(versao)) == str(comum / 'empresa.env')

    os.environ['EMPRESA_ENV'] = str(comum / 'nao-existe.env')
    with caplog.at_level(logging.WARNING):
        assert configuracao.carregar(str(versao)) == []
    assert 'CFG_Y' not in os.environ  # não cai para a busca
    assert 'nao-existe.env' in caplog.text


def test_credenciais_relativas_pela_pasta_do_arquivo_que_definiu(erp_web):
    comum, versao = erp_web
    escrever(comum, 'empresa.env', f'{CRED}=credenciais.json\n')
    escrever(comum, 'credenciais.json', '{}')
    escrever(versao, 'credenciais.json', '{}')  # não vale: quem definiu a chave foi o empresa.env

    configuracao.carregar(str(versao))
    assert os.environ[CRED] == str(comum / 'credenciais.json')


def test_credenciais_relativas_no_local_e_no_processo(erp_web):
    comum, versao = erp_web
    escrever(comum, 'empresa.env', f'{CRED}=credenciais.json\n')
    escrever(versao, '.env', f'{CRED}=chaves{os.sep}sa.json\n')
    configuracao.carregar(str(versao))
    assert os.environ[CRED] == str(versao / 'chaves' / 'sa.json')

    os.environ[CRED] = 'do-processo.json'
    configuracao.carregar(str(versao))
    assert os.environ[CRED] == str(versao / 'do-processo.json')


def test_credenciais_sem_definir_procura_na_versao_e_depois_no_comum(erp_web):
    comum, versao = erp_web
    escrever(comum, 'empresa.env', 'CFG_Z=1\n')

    configuracao.carregar(str(versao))
    assert CRED not in os.environ  # nenhum credenciais.json: nada é inventado

    escrever(comum, 'credenciais.json', '{}')
    configuracao.carregar(str(versao))
    assert os.environ[CRED] == str(comum / 'credenciais.json')

    del os.environ[CRED]
    escrever(versao, 'credenciais.json', '{}')
    configuracao.carregar(str(versao))
    assert os.environ[CRED] == str(versao / 'credenciais.json')


def test_sem_arquivo_comum_igual_ao_load_dotenv(tmp_path):
    base = tmp_path / 'sistema'
    escrever(base, '.env', '# comentário\nexport CFG_EXP=1\nCFG_ASPAS="a b # c"\nCFG_COM=x # nota\n'
                           'CFG_VAZIA=\nCFG_SEM_IGUAL\nCFG_PROC=arquivo\n')
    escrever(base, 'credenciais.json', '{}')
    os.environ['CFG_PROC'] = 'processo'
    antes = dict(os.environ)

    load_dotenv(str(base / '.env'))
    esperado = dict(os.environ)
    os.environ.clear()
    os.environ.update(antes)

    assert configuracao.carregar(str(base)) == [str(base / '.env')]
    obtido = dict(os.environ)
    assert obtido.pop(CRED) == str(base / 'credenciais.json')  # o que o ia.configurar fazia antes
    assert obtido == esperado


def test_sem_nenhum_arquivo(tmp_path):
    antes = dict(os.environ)
    assert configuracao.carregar(str(tmp_path)) == []
    assert dict(os.environ) == antes


def test_nao_loga_valores(erp_web, caplog, capsys):
    comum, versao = erp_web
    escrever(comum, 'empresa.env', 'DB_PASSWORD=segredo-do-comum\nGOOGLE_PROJECT_ID=projeto-secreto\n')
    escrever(versao, '.env', 'DB_USERNAME=usuario-secreto\n')

    with caplog.at_level(logging.DEBUG):
        usados = configuracao.carregar(str(versao))
        os.environ['EMPRESA_ENV'] = str(comum / 'nao-existe.env')
        configuracao.carregar(str(versao))

    saida = capsys.readouterr()
    texto = caplog.text + saida.out + saida.err + ' '.join(usados)
    for segredo in ('segredo-do-comum', 'projeto-secreto', 'usuario-secreto'):
        assert segredo not in texto
    assert all(os.path.isfile(u) for u in usados)

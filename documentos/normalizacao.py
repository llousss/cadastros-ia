"""Padronização do que a IA devolve antes de ir para a tela e para o banco do ERP.

A IA lê o documento; aqui o valor vira o formato que o ERP espera (datas de verdade, pesos em kg,
RG com o dígito X, órgão expedidor "SSP/SP", tamanhos das colunas). Nada aqui acessa rede ou banco.
"""
import re
import unicodedata
from datetime import datetime

from ia_extracao import UFS, ler_data, so_digitos

CATEGORIAS_CNH = ['A', 'B', 'C', 'D', 'E', 'AB', 'AC', 'AD', 'AE']
_PARTICULAS = {'DA', 'DE', 'DO', 'DAS', 'DOS', 'E', "D'", 'DI', 'DU'}


def texto(valor, limite=None):
    """Texto sem espaços sobrando, cortado no tamanho da coluna. Vazio vira None."""
    if valor is None:
        return None
    t = re.sub(r'\s+', ' ', str(valor)).strip()
    if not t:
        return None
    return t[:limite] if limite else t


def maiusculo(valor, limite=None):
    return (texto(valor, limite) or '').upper() or None


def sem_acento(t):
    return ''.join(c for c in unicodedata.normalize('NFD', t or '') if unicodedata.category(c) != 'Mn')


# --- documentos -------------------------------------------------------------------------------
def alfanumerico(valor):
    """Dígitos e letras maiúsculas: CPF, CNPJ (inclusive o alfanumérico), placa."""
    return re.sub(r'[^0-9A-Z]', '', str(valor).upper()) if valor else ''


def tipo_pessoa(cpf_cnpj):
    """'F' para 11 posições, 'J' para 14, None se não der para saber."""
    tamanho = len(alfanumerico(cpf_cnpj))
    return 'F' if tamanho == 11 else 'J' if tamanho == 14 else None


def formatar_cpf_cnpj(valor):
    """000.000.000-00 ou 00.000.000/0000-00 (CNPJ alfanumérico mantém as letras)."""
    d = alfanumerico(valor)
    if len(d) == 11:
        return f'{d[:3]}.{d[3:6]}.{d[6:9]}-{d[9:]}'
    if len(d) == 14:
        return f'{d[:2]}.{d[2:5]}.{d[5:8]}/{d[8:12]}-{d[12:]}'
    return texto(valor)


def rg(valor):
    """Número do RG sem pontuação, mantendo o dígito X do final (comum em SP)."""
    t = alfanumerico(valor)
    if not t:
        return None
    corpo, final = t[:-1], t[-1]
    return so_digitos(corpo) + (final if final.isdigit() or final == 'X' else '') or None


def orgao_expedidor(valor, uf=None, limite=6):
    """'SSP SP', 'SSP-SP', 'ssp/sp', 'SSP' + uf='SP' -> 'SSP/SP'. Sem espaço para a UF, fica só o órgão."""
    t = sem_acento(texto(valor) or '').upper()
    if not t:
        return None
    partes = re.findall(r'[A-Z]+', t)
    if not partes:
        return None
    uf_lida = partes[-1] if len(partes) > 1 and partes[-1] in UFS else None
    if not uf_lida and len(partes) > 1 and len('/'.join(partes)) <= limite:
        return '/'.join(partes)  # ex.: 'SJS/II' (sufixo que não é UF)
    orgao = ''.join(partes[:-1] if uf_lida else partes)
    uf_final = uf_lida or (uf.strip().upper() if uf and uf.strip().upper() in UFS else None)
    if not orgao:
        return None
    if uf_final and len(orgao) + 3 <= limite:
        return f'{orgao}/{uf_final}'
    return orgao[:limite]


def categoria_cnh(valor):
    t = alfanumerico(valor)
    return t if t in CATEGORIAS_CNH else None


def placa(valor):
    """ABC-1234 ou ABC-1D23 (com traço, como a tela mostra)."""
    t = alfanumerico(valor)
    return f'{t[:3]}-{t[3:]}' if len(t) == 7 else (texto(valor) or None)


def chassi(valor):
    """VIN não usa I, O e Q: quando a leitura troca 0 por O, 1 por I, corrige."""
    t = alfanumerico(valor)
    if len(t) == 17:
        t = t.replace('I', '1').replace('O', '0').replace('Q', '0')
    return t or None


def cep(valor):
    d = so_digitos(valor)
    return d if len(d) == 8 else (d or None)


def formatar_cep(valor):
    d = so_digitos(valor)
    return f'{d[:2]}.{d[2:5]}-{d[5:]}' if len(d) == 8 else (d or None)


def inteiro(valor, maximo=None):
    """'123', '123A', 'Nº 45' -> int; 'S/N' ou vazio -> None. Acima de maximo também vira None."""
    d = so_digitos(valor)
    if not d:
        return None
    n = int(d)
    return None if maximo is not None and n > maximo else n


# --- datas ------------------------------------------------------------------------------------
def data(valor):
    """date ou None. Aceita AAAA-MM-DD[ hh:mm:ss], DD/MM/AAAA, DD-MM-AAAA e DD.MM.AAAA."""
    return ler_data(valor)


def data_tela(valor):
    """Formato mostrado na tela: DD/MM/AAAA."""
    d = data(valor)
    return f'{d:%d/%m/%Y}' if d else None


def data_banco(valor):
    """datetime para o pyodbc (sem texto ambíguo para o SQL Server) ou None, nunca ''."""
    d = data(valor)
    return datetime(d.year, d.month, d.day) if d else None


# --- pesos ------------------------------------------------------------------------------------
def _numero(valor):
    """'45,00' -> 45.0; '45.000' -> 45000; '45.000,50' -> 45000.5; '45 t' -> 45.0."""
    t = str(valor or '').strip().upper().replace(' ', '')
    t = re.sub(r'(KG|T|TON|TONELADAS?)$', '', t)
    if not re.search(r'\d', t):
        return None
    if ',' in t:
        t = t.replace('.', '').replace(',', '.')
    elif re.fullmatch(r'\d{1,3}(\.\d{3})+', t):
        t = t.replace('.', '')
    try:
        return float(re.sub(r'[^0-9.]', '', t))
    except ValueError:
        return None


def peso_kg(valor):
    """Peso em kg. No CRLV o peso vem em toneladas sem a unidade: abaixo de 100 multiplica por 1.000."""
    n = _numero(valor)
    if not n:
        return None
    return int(round(n * 1000 if n < 100 else n))


def peso_t(valor, maximo=999.99):
    """Peso em toneladas com 2 casas (CMT): 45 -> 45.0; 45000 -> 45.0."""
    n = _numero(valor)
    if not n:
        return None
    t = round(n / 1000 if n >= 1000 else n, 2)
    return t if t <= maximo else None


# --- nomes ------------------------------------------------------------------------------------
def nome_abreviado(nome, limite=20):
    """Primeiro nome + o próximo que não seja preposição: 'MARIA DE SOUZA' -> 'MARIA SOUZA'."""
    partes = (maiusculo(nome) or '').split()
    if not partes:
        return None
    resto = [p for p in partes[1:] if p not in _PARTICULAS]
    abreviado = f'{partes[0]} {resto[0]}' if resto else partes[0]
    if len(abreviado) > limite:
        abreviado = partes[0]
    return abreviado[:limite]


def separar_municipio_uf(municipio, uf=None):
    """'SAO PAULO/SP', 'São Paulo - SP', 'SAO PAULO SP' -> ('SAO PAULO', 'SP')."""
    t = texto(municipio)
    uf_final = (uf or '').strip().upper() or None
    if not t:
        return None, uf_final
    m = re.match(r'^(.*?)[\s/\-–(]+([A-Za-z]{2})\)?$', t)
    if m and m.group(2).upper() in UFS and (not uf_final or m.group(2).upper() == uf_final):
        return m.group(1).strip(), m.group(2).upper()
    return t, uf_final

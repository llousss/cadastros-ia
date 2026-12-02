"""Extração de dados de documentos com Gemini (Vertex AI) e validação de documentos brasileiros.

Mesmo arquivo em documentos/, nota-fiscal/ e em outros sistemas da empresa:
ao corrigir algo aqui, copiar para os outros.

Variáveis de ambiente (carregadas por configuracao.carregar: processo > .env local > empresa.env):
    GOOGLE_PROJECT_ID, GOOGLE_LOCATION      projeto e região do Vertex AI
    GOOGLE_APPLICATION_CREDENTIALS          JSON da service account, já absoluto (configuracao.py)
    GEMINI_MODEL                            modelo (padrão: MODELO_PADRAO)
    GEMINI_TIMEOUT_S                        tempo máximo por tentativa, em segundos (padrão: 60)
    GEMINI_TENTATIVAS                       tentativas por documento (padrão: 2)
"""
import copy
import hashlib
import json
import os
import re
import threading
import time
from collections import OrderedDict
from datetime import date, datetime

from google import genai
from google.genai import types

MODELO_PADRAO = 'gemini-3.5-flash-lite'  # mais rápido que o 3.5-flash; só responde em GOOGLE_LOCATION=global
UFS = ['AC', 'AL', 'AM', 'AP', 'BA', 'CE', 'DF', 'ES', 'GO', 'MA', 'MG', 'MS', 'MT', 'PA', 'PB',
       'PE', 'PI', 'PR', 'RJ', 'RN', 'RO', 'RR', 'RS', 'SC', 'SE', 'SP', 'TO']
MIMES_ACEITOS = {'application/pdf', 'image/jpeg', 'image/png', 'image/webp', 'image/heic', 'image/heif'}
_MIME_POR_EXTENSAO = {'.pdf': 'application/pdf', '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg',
                      '.png': 'image/png', '.webp': 'image/webp', '.heic': 'image/heic',
                      '.heif': 'image/heif', '.xml': 'text/xml'}

_lock = threading.Lock()
_cliente = None
_cache = OrderedDict()  # resultado por hash dos arquivos: não paga duas vezes o mesmo documento
_CACHE_MAX = 200
_MAX_SAIDA = 16384  # tokens de saída + raciocínio (uso normal < 3.000): se a IA entrar em repetição, para logo
_arquivo_uso = None


def configurar(pasta_base):
    """Define onde gravar o log de uso (uso_ia.log).

    O caminho das credenciais já vem resolvido por configuracao.carregar(), chamado antes.
    """
    global _arquivo_uso
    _arquivo_uso = os.path.join(pasta_base, 'uso_ia.log')


def modelo_atual():
    return os.environ.get('GEMINI_MODEL') or MODELO_PADRAO


def _timeout_s():
    return int(os.environ.get('GEMINI_TIMEOUT_S') or 60)


def _tentativas():
    return max(1, int(os.environ.get('GEMINI_TENTATIVAS') or 2))


def _obter_cliente():
    """Cliente único. Pior caso de espera: tentativas x timeout (padrão 2 x 60 s), nunca 8 minutos."""
    global _cliente
    with _lock:
        if _cliente is None:
            _cliente = genai.Client(
                vertexai=True,
                project=os.environ.get('GOOGLE_PROJECT_ID'),
                location=os.environ.get('GOOGLE_LOCATION') or 'global',
                http_options=types.HttpOptions(
                    timeout=_timeout_s() * 1000,
                    retry_options=types.HttpRetryOptions(
                        attempts=_tentativas(), initial_delay=2.0, max_delay=10.0,
                        http_status_codes=[408, 429, 500, 502, 503, 504]),
                ),
            )
        return _cliente


def _mensagem_de_erro(erro):
    """Texto para a tela: o que houve e o que fazer."""
    nome = type(erro).__name__
    if 'Timeout' in nome:
        return (f'A IA não respondeu em {_timeout_s()} s ({_tentativas()} tentativas). '
                'Tente de novo em alguns minutos; se repetir, envie uma foto do documento.')
    codigo = getattr(erro, 'code', None)
    if codigo == 429:
        return 'Limite de uso da IA atingido no momento. Aguarde um minuto e tente de novo.'
    if codigo in (500, 502, 503, 504):
        return f'O serviço da IA está instável (erro {codigo}). Tente de novo em alguns minutos.'
    if 'Connect' in nome:
        return 'Sem conexão com o serviço da IA. Verifique a internet do servidor e tente de novo.'
    return f'Falha ao consultar a IA ({nome}): {erro}'


def mime_do_arquivo(nome, content_type=None):
    """MIME confiável: o navegador às vezes manda vazio ou application/octet-stream."""
    ext = os.path.splitext(nome or '')[1].lower()
    if content_type and content_type not in ('application/octet-stream', ''):
        return 'text/xml' if content_type == 'application/xml' else content_type
    return _MIME_POR_EXTENSAO.get(ext, content_type or 'application/octet-stream')


def ler_uploads(arquivos):
    """Converte request.files.getlist(...) em [(bytes, mime, nome)], recusando tipos não suportados."""
    documentos = []
    for arquivo in arquivos:
        if not arquivo or not arquivo.filename:
            continue
        mime = mime_do_arquivo(arquivo.filename, arquivo.content_type)
        if mime not in MIMES_ACEITOS and mime != 'text/xml':
            raise ValueError(f'Tipo de arquivo não suportado: {arquivo.filename} ({mime}). '
                             'Envie PDF ou imagem (JPG, PNG, WEBP, HEIC).')
        documentos.append((arquivo.read(), mime, arquivo.filename))
    return documentos


def esquema(campos):
    """Monta o response_schema: {nome: descrição} ou {nome: {'descricao': ..., 'enum': [...]}}.

    Todos os campos são texto anulável, para o front continuar recebendo o mesmo formato de antes.
    """
    propriedades = {}
    for nome, spec in campos.items():
        if isinstance(spec, str):
            spec = {'descricao': spec}
        prop = {'type': 'STRING', 'nullable': True, 'description': spec['descricao']}
        if spec.get('enum'):
            prop['enum'] = spec['enum']
        propriedades[nome] = prop
    return {'type': 'OBJECT', 'properties': propriedades,
            'required': list(campos), 'property_ordering': list(campos)}


def extrair_json(documentos, prompt, schema, rotulo='extracao'):
    """Envia os documentos [(bytes, mime, ...)] ao Gemini e devolve o JSON já validado pelo schema."""
    modelo = modelo_atual()
    h = hashlib.sha256()
    for parte in (modelo, prompt, json.dumps(schema, sort_keys=True)):
        h.update(parte.encode('utf-8'))
    for doc in documentos:
        h.update(doc[1].encode('utf-8'))
        h.update(hashlib.sha256(doc[0]).digest())
    chave = h.hexdigest()

    with _lock:
        em_cache = copy.deepcopy(_cache.get(chave))
        if em_cache is not None:
            _cache.move_to_end(chave)
    if em_cache is not None:
        _registrar_uso(rotulo, modelo, None, 0.0, cache=True)
        return em_cache

    partes = [types.Part.from_bytes(data=doc[0], mime_type=doc[1]) for doc in documentos] + [prompt]
    inicio = time.monotonic()
    try:
        resposta = _obter_cliente().models.generate_content(
            model=modelo,
            contents=partes,
            config=types.GenerateContentConfig(
                temperature=0,
                max_output_tokens=_MAX_SAIDA,
                response_mime_type='application/json',
                response_schema=schema,
                automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
            ),
        )
    except Exception as erro:
        _registrar_uso(rotulo, modelo, None, time.monotonic() - inicio, origem=f'erro:{type(erro).__name__}')
        raise RuntimeError(_mensagem_de_erro(erro)) from erro
    duracao = time.monotonic() - inicio

    motivo = resposta.candidates[0].finish_reason if resposta.candidates else None
    try:
        if not resposta.text:
            raise ValueError('vazio')
        dados = json.loads(resposta.text)
    except ValueError:
        _registrar_uso(rotulo, modelo, resposta.usage_metadata, duracao, origem=f'erro:resposta-{motivo}')
        raise RuntimeError(f'A IA não devolveu dados válidos ({motivo or "sem resposta"}). '
                           'Tente de novo ou envie o PDF original / outra foto.')
    _registrar_uso(rotulo, modelo, resposta.usage_metadata, duracao)

    with _lock:
        _cache[chave] = dados
        while len(_cache) > _CACHE_MAX:
            _cache.popitem(last=False)
    return copy.deepcopy(dados)


def _registrar_uso(rotulo, modelo, uso, duracao, cache=False, origem=None):
    """Uma linha por chamada em uso_ia.log (separado por ;) para acompanhar volume, custo e falhas.

    origem: 'api', 'cache' ou 'erro:<tipo>' (timeout, resposta vazia...), para achar falhas no log.
    """
    if not _arquivo_uso:
        return
    entrada = getattr(uso, 'prompt_token_count', 0) or 0
    saida = getattr(uso, 'candidates_token_count', 0) or 0
    raciocinio = getattr(uso, 'thoughts_token_count', 0) or 0
    linha = (f"{datetime.now():%Y-%m-%d %H:%M:%S};{rotulo};{modelo};{origem or ('cache' if cache else 'api')};"
             f"{entrada};{saida};{raciocinio};{duracao:.1f}\n")
    try:
        with _lock:
            novo = not os.path.exists(_arquivo_uso)
            with open(_arquivo_uso, 'a', encoding='utf-8') as f:
                if novo:
                    f.write('data;rotina;modelo;origem;tokens_entrada;tokens_saida;tokens_raciocinio;segundos\n')
                f.write(linha)
    except OSError:
        pass  # log de uso nunca pode derrubar a extração


# --------------------------------------------------------------------------------------
# Validações (dígitos verificadores e formatos). Só geram avisos; quem decide é o usuário.
# --------------------------------------------------------------------------------------
def so_digitos(valor):
    return re.sub(r'\D', '', str(valor)) if valor else ''


def _alfanumerico(valor):
    """Mantém dígitos e letras maiúsculas (CNPJ alfanumérico, em vigor desde jul/2026)."""
    return re.sub(r'[^0-9A-Z]', '', str(valor).upper()) if valor else ''


def cpf_valido(cpf):
    d = so_digitos(cpf)
    if len(d) != 11 or d == d[0] * 11:
        return False
    for n in (9, 10):
        soma = sum(int(d[i]) * (n + 1 - i) for i in range(n))
        if (soma * 10) % 11 % 10 != int(d[n]):
            return False
    return True


def cnpj_valido(cnpj):
    """Aceita o CNPJ numérico e o alfanumérico (letras valem ord(c) - 48 no cálculo)."""
    c = _alfanumerico(cnpj)
    if len(c) != 14 or not c[12:].isdigit() or c == c[0] * 14:
        return False
    valores = [ord(ch) - 48 for ch in c]
    for tamanho in (12, 13):
        pesos = [6, 5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2][13 - tamanho:]
        resto = sum(v * p for v, p in zip(valores[:tamanho], pesos)) % 11
        if (0 if resto < 2 else 11 - resto) != valores[tamanho]:
            return False
    return True


def chave_nfe_valida(chave):
    """Chave de acesso de 44 posições com DV módulo 11 (pesos 2 a 9 da direita para a esquerda)."""
    c = _alfanumerico(chave)
    if len(c) != 44 or not c[:6].isdigit() or not c[20:].isdigit():
        return False
    valores = [ord(ch) - 48 for ch in c[:43]]
    soma = sum(v * (2 + i % 8) for i, v in enumerate(reversed(valores)))
    resto = soma % 11
    return (0 if resto < 2 else 11 - resto) == int(c[43])


def decompor_chave(chave):
    """Campos embutidos na chave: servem para conferir o que a IA leu no DANFE."""
    c = _alfanumerico(chave)
    documento = c[6:20]
    if documento.startswith('000') and cpf_valido(documento[3:]) and not cnpj_valido(documento):
        documento = documento[3:]  # emitente pessoa física: CPF com zeros à esquerda
    return {
        'uf': c[0:2], 'ano': 2000 + int(c[2:4]), 'mes': int(c[4:6]), 'cnpj_emitente': documento,
        'modelo': c[20:22], 'serie': str(int(c[22:25])), 'numero': str(int(c[25:34])),
    }


def renavam_valido(renavam):
    d = so_digitos(renavam).zfill(11)
    if len(d) != 11 or d == '0' * 11:
        return False
    soma = sum(int(x) * p for x, p in zip(d[:10], [3, 2, 9, 8, 7, 6, 5, 4, 3, 2]))
    return (soma * 10) % 11 % 10 == int(d[10])


def pis_valido(pis):
    d = so_digitos(pis)
    if len(d) != 11 or d == d[0] * 11:
        return False
    resto = sum(int(x) * p for x, p in zip(d[:10], [3, 2, 9, 8, 7, 6, 5, 4, 3, 2])) % 11
    return (0 if resto < 2 else 11 - resto) == int(d[10])


def placa_valida(placa):
    """Padrão antigo (ABC-1234) ou Mercosul (ABC1D23)."""
    return bool(re.fullmatch(r'[A-Z]{3}-?\d[A-Z0-9]\d{2}', str(placa or '').strip().upper()))


def chassi_valido(chassi):
    """VIN de 17 caracteres, sem I, O e Q."""
    return bool(re.fullmatch(r'[A-HJ-NPR-Z0-9]{17}', re.sub(r'\s', '', str(chassi or '').upper())))


def ler_data(valor):
    """Aceita 'YYYY-MM-DD[ HH:MM:SS]', 'DD/MM/YYYY', 'DD-MM-YYYY' e 'DD.MM.YYYY'. Devolve date ou None."""
    texto = re.sub(r'^(\d{2})[.-](\d{2})[.-](\d{4})', r'\1/\2/\3', str(valor or '').strip())
    for formato, tamanho in (('%Y-%m-%d', 10), ('%d/%m/%Y', 10)):
        try:
            return datetime.strptime(texto[:tamanho], formato).date()
        except ValueError:
            continue
    return None


def validar(dados, regras):
    """Aplica regras {campo: tipo} e devolve {campo: mensagem} só com o que está errado.

    Campos vazios não geram aviso (a obrigatoriedade continua na tela).
    """
    hoje = date.today()
    avisos = {}
    for campo, tipo in regras.items():
        valor = dados.get(campo)
        if valor in (None, ''):
            continue
        digitos = so_digitos(valor)
        mensagem = None
        if tipo == 'cpf' and not cpf_valido(valor):
            mensagem = 'CPF com dígito verificador inválido — confira no documento.'
        elif tipo == 'cnpj' and not cnpj_valido(valor):
            mensagem = 'CNPJ com dígito verificador inválido — confira no documento.'
        elif tipo == 'cpf_cnpj':
            tamanho = len(_alfanumerico(valor))
            if not (cpf_valido(valor) if tamanho == 11 else cnpj_valido(valor) if tamanho == 14 else False):
                mensagem = 'CPF/CNPJ inválido (dígito verificador ou tamanho) — confira no documento.'
        elif tipo == 'chave_nfe' and not chave_nfe_valida(valor):
            mensagem = 'Chave de acesso inválida (precisa de 44 dígitos e DV correto).'
        elif tipo == 'renavam' and not renavam_valido(valor):
            mensagem = 'RENAVAM com dígito verificador inválido.'
        elif tipo == 'pis' and not pis_valido(valor):
            mensagem = 'PIS/NIS com dígito verificador inválido.'
        elif tipo == 'placa' and not placa_valida(valor):
            mensagem = 'Placa fora do padrão (ABC-1234 ou ABC1D23).'
        elif tipo == 'chassi' and not chassi_valido(valor):
            mensagem = 'Chassi deveria ter 17 caracteres (sem I, O ou Q). Confira se é veículo antigo.'
        elif tipo == 'cep' and len(digitos) != 8:
            mensagem = 'CEP deveria ter 8 dígitos.'
        elif tipo == 'ano' and not (len(digitos) == 4 and 1950 <= int(digitos) <= hoje.year + 1):
            mensagem = 'Ano fora do intervalo esperado.'
        elif tipo in ('data', 'data_passada', 'nascimento', 'validade_cnh'):
            d = ler_data(valor)
            if d is None:
                mensagem = 'Data em formato inesperado.'
            elif tipo in ('data_passada', 'nascimento') and d > hoje:
                mensagem = 'Data no futuro — confira.'
            elif tipo == 'nascimento' and not (1900 <= d.year <= hoje.year - 16):
                mensagem = 'Data de nascimento improvável — confira.'
            elif tipo == 'validade_cnh' and d < hoje:
                mensagem = f'CNH vencida em {d:%d/%m/%Y}.'
        if mensagem:
            avisos[campo] = mensagem
    return avisos

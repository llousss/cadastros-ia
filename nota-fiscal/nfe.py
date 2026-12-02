"""Leitura de NF-e sem IA: XML da nota e chave de acesso (texto do PDF ou código de barras do DANFE).

A chave traz UF, ano/mês, CNPJ do emitente, série e número, com dígito verificador. Quando ela é
lida de forma exata, serve para corrigir o que a IA leu no DANFE. Com o XML, nem é preciso chamar a IA.

Bibliotecas opcionais (sem elas o sistema só não usa o recurso correspondente):
    pypdf      texto de PDFs digitais
    pypdfium2  converte PDF escaneado em imagem para ler o código de barras
    zxing-cpp  + Pillow  leitura do código de barras (Code 128) em imagens
"""
import io
import re
import xml.etree.ElementTree as ET

from ia_extracao import _alfanumerico, chave_nfe_valida, decompor_chave, so_digitos

# 44 posições, aceitando os espaços/pontos com que o DANFE agrupa a chave de 4 em 4.
# Lookahead para testar todas as posições de início (uma leitura errada não "consome" a certa).
_PADRAO_CHAVE = re.compile(r'(?<!\d)(?=(\d(?:[ .]?[0-9A-Z]){42}[ .]?\d)(?!\d))')
_CODIGOS_UF = {'11', '12', '13', '14', '15', '16', '17', '21', '22', '23', '24', '25', '26', '27', '28',
               '29', '31', '32', '33', '35', '41', '42', '43', '50', '51', '52', '53'}


def chave_plausivel(chave):
    """DV correto e estrutura de NF-e modelo 55 (UF, mês e modelo), para evitar falso positivo."""
    return (chave_nfe_valida(chave) and chave[:2] in _CODIGOS_UF
            and 1 <= int(chave[4:6]) <= 12 and chave[20:22] == '55')


def _texto(no, caminho):
    achado = no.find(caminho) if no is not None else None
    return achado.text.strip() if achado is not None and achado.text else ''


def _numero(valor):
    try:
        return float(valor.replace(',', '.')) if valor else 0.0
    except ValueError:
        return 0.0


def _formatar(valor):
    return f'{valor:.3f}'.rstrip('0').rstrip('.') if valor else ''


def ler_xml_nfe(conteudo):
    """Extrai do XML da NF-e (nfeProc ou NFe) os mesmos campos que a IA devolve para o DANFE."""
    try:
        raiz = ET.fromstring(conteudo)
    except ET.ParseError as erro:
        raise ValueError(f'XML inválido: {erro}') from erro
    inf = raiz if raiz.tag.endswith('infNFe') else raiz.find('.//{*}infNFe')
    if inf is None:
        raise ValueError('O XML enviado não é de uma NF-e (grupo infNFe não encontrado).')

    ide, emit, dest = inf.find('{*}ide'), inf.find('{*}emit'), inf.find('{*}dest')
    volumes = inf.findall('{*}transp/{*}vol')
    produtos = inf.findall('{*}det/{*}prod')
    descricoes = {_texto(p, '{*}xProd') for p in produtos} - {''}

    emissao = _texto(ide, '{*}dhEmi') or _texto(ide, '{*}dEmi')
    data_emissao = (emissao[:10] + ' ' + (emissao[11:19] if len(emissao) >= 19 else '00:00:00')) if emissao else ''

    return {
        'chave_acesso': _alfanumerico(inf.get('Id', ''))[-44:],
        'cnpj_remetente': _texto(emit, '{*}CNPJ') or _texto(emit, '{*}CPF'),
        'cep_remetente': _texto(emit, '{*}enderEmit/{*}CEP'),
        'cnpj_destinatario': _texto(dest, '{*}CNPJ') or _texto(dest, '{*}CPF'),
        'cep_destinatario': _texto(dest, '{*}enderDest/{*}CEP'),
        'serie': _texto(ide, '{*}serie'),
        'numero_nota': _texto(ide, '{*}nNF'),
        'data_emissao': data_emissao,
        'cfop': _texto(produtos[0], '{*}CFOP') if produtos else '',
        'especie': next((_texto(v, '{*}esp') for v in volumes if _texto(v, '{*}esp')), ''),
        'quantidade': _formatar(sum(_numero(_texto(v, '{*}qVol')) for v in volumes)),
        'peso_bruto': _formatar(sum(_numero(_texto(v, '{*}pesoB')) for v in volumes)),
        'valor_total': _texto(inf, '{*}total/{*}ICMSTot/{*}vNF'),
        'descricao_produto': descricoes.pop() if len(descricoes) == 1 else ('DIVERSOS' if descricoes else ''),
    }


def _chaves_no_texto(texto):
    for bruto in _PADRAO_CHAVE.findall(texto.upper()):
        chave = _alfanumerico(bruto)
        if chave_plausivel(chave):
            yield chave


def _chave_do_codigo_de_barras(imagem):
    try:
        import zxingcpp
    except ImportError:
        return None
    for resultado in zxingcpp.read_barcodes(imagem):
        chave = _alfanumerico(resultado.text)
        if chave_plausivel(chave):
            return chave
    return None


def _imagens_do_pdf(conteudo, paginas=2):
    try:
        import pypdfium2
    except ImportError:
        return
    pdf = pypdfium2.PdfDocument(conteudo)
    try:
        for indice in range(min(len(pdf), paginas)):
            yield pdf[indice].render(scale=3).to_pil()
    finally:
        pdf.close()


def ler_chave(conteudo, mime):
    """Procura a chave de acesso de forma exata: texto do PDF e depois código de barras.

    É só uma conferência: qualquer falha (arquivo corrompido, biblioteca ausente) devolve (None, None)
    e a leitura da IA segue normalmente.
    """
    try:
        return _ler_chave(conteudo, mime)
    except Exception:
        return None, None


def _ler_chave(conteudo, mime):
    if mime == 'application/pdf':
        try:
            from pypdf import PdfReader
            texto = '\n'.join(p.extract_text() or '' for p in PdfReader(io.BytesIO(conteudo)).pages[:2])
            chave = next(_chaves_no_texto(texto), None)
            if chave:
                return chave, 'texto do PDF'
        except Exception:
            pass  # PDF escaneado ou protegido: tenta o código de barras
        for imagem in _imagens_do_pdf(conteudo):
            chave = _chave_do_codigo_de_barras(imagem)
            if chave:
                return chave, 'código de barras'
        return None, None
    try:
        from PIL import Image, ImageOps
        imagem = ImageOps.exif_transpose(Image.open(io.BytesIO(conteudo)))
    except Exception:
        return None, None
    chave = _chave_do_codigo_de_barras(imagem)
    return (chave, 'código de barras') if chave else (None, None)


def conferir_com_chave(dados, chave, origem):
    """Usa a chave lida de forma exata para corrigir chave, CNPJ do emitente, série e número.

    Devolve {campo: aviso} com o que foi corrigido ou não bate.
    """
    avisos = {}
    partes = decompor_chave(chave)

    def corrigir(campo, correto, lido):
        if _alfanumerico(lido) != _alfanumerico(correto):
            if lido:
                avisos[campo] = f'Corrigido pela chave de acesso ({origem}). A IA tinha lido "{lido}".'
            dados[campo] = correto

    corrigir('chave_acesso', chave, dados.get('chave_acesso'))
    corrigir('cnpj_remetente', partes['cnpj_emitente'], dados.get('cnpj_remetente'))
    serie_lida = so_digitos(dados.get('serie'))
    corrigir('serie', partes['serie'], str(int(serie_lida)) if serie_lida else '')
    numero_lido = so_digitos(dados.get('numero_nota'))
    corrigir('numero_nota', partes['numero'], str(int(numero_lido)) if numero_lido else '')

    emissao = str(dados.get('data_emissao') or '')
    if emissao[:7] and emissao[:7] != f"{partes['ano']:04d}-{partes['mes']:02d}":
        avisos['data_emissao'] = (f"A chave indica emissão em {partes['mes']:02d}/{partes['ano']}; "
                                  'confira a data lida.')
    return avisos

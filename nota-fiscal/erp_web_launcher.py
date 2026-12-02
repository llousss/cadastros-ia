"""Entrada do executável ERP web; usa a mesma aplicação do app.py (versão localhost).

Sobe em 127.0.0.1 numa porta livre, abre o Edge em modo app e encerra sozinho cerca de dois
minutos depois que a janela é fechada (a página manda /heartbeat a cada 30 s).

A configuração vem de configuracao.carregar() (chamado pelo app): .env ao lado do .exe e/ou o
empresa.env da pasta comum acima da pasta da versão. A cada abertura, inicializacao.log (ao lado
do .exe) registra quais arquivos valeram, só os caminhos.
"""
from datetime import datetime
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time

from flask import jsonify
from waitress import create_server
from app import app, arquivos_config, base_dir

app.config['ERP_WEB_MODE'] = True
ultimo_sinal = time.monotonic()
requisicoes_ativas = 0
trava = threading.Lock()


@app.before_request
def inicio_requisicao():
    global requisicoes_ativas
    with trava:
        requisicoes_ativas += 1


@app.teardown_request
def fim_requisicao(erro):
    global requisicoes_ativas, ultimo_sinal
    with trava:
        requisicoes_ativas -= 1
        ultimo_sinal = time.monotonic()


@app.get('/heartbeat')
def heartbeat():
    return jsonify(status='ok')


def abrir_navegador(porta):
    candidatos = [Path(os.environ.get(chave, '')) / 'Microsoft/Edge/Application/msedge.exe'
                  for chave in ('PROGRAMFILES(X86)', 'PROGRAMFILES', 'LOCALAPPDATA')]
    edge = next((str(p) for p in candidatos if p.is_file()), shutil.which('msedge'))
    url = f'http://127.0.0.1:{porta}'
    if edge:
        subprocess.Popen([edge, f'--app={url}'])
    else:
        import webbrowser
        webbrowser.open(url)


def vigiar(servidor):
    while True:
        time.sleep(2)
        with trava:
            expirou = requisicoes_ativas == 0 and time.monotonic() - ultimo_sinal > 120
        if expirou:
            servidor.close()
            os._exit(0)


def resumo_configuracao():
    """Arquivos de configuração usados e onde estão as credenciais (caminhos, nunca valores)."""
    credenciais = os.environ.get('GOOGLE_APPLICATION_CREDENTIALS')
    if not credenciais:
        situacao = 'não definidas'
    elif os.path.isfile(credenciais):
        situacao = credenciais
    else:
        situacao = f'{credenciais} (arquivo não existe)'
    return {'arquivos': arquivos_config, 'credenciais': situacao}


def registrar_inicio():
    resumo = resumo_configuracao()
    texto = (f"{datetime.now():%Y-%m-%d %H:%M:%S} {sys.executable}\n"
             f"Configuração: {', '.join(resumo['arquivos']) or 'nenhum arquivo'}\n"
             f"Credenciais: {resumo['credenciais']}\n")
    try:
        Path(base_dir, 'inicializacao.log').write_text(texto, encoding='utf-8')
    except OSError:
        pass  # sem permissão de escrita na pasta da versão: o log não pode impedir a abertura


def teste_rapido(relatorio):
    """Confere os recursos empacotados sem abrir porta, chamar a IA ou consultar o banco."""
    import nfe
    cliente = app.test_client()
    resultado = {url: cliente.get(url).status_code == 200
                 for url in ('/', '/static/icone.svg', '/heartbeat')}
    xml = b'<NFe xmlns="http://www.portalfiscal.inf.br/nfe"><infNFe Id="NFe1"><ide><nNF>7</nNF></ide></infNFe></NFe>'
    resultado['leitura_xml'] = nfe.ler_xml_nfe(xml)['numero_nota'] == '7'
    for modulo in ('configuracao', 'dotenv', 'google.genai', 'pypdf', 'pypdfium2', 'zxingcpp', 'PIL'):
        try:
            __import__(modulo)
            resultado[modulo] = True
        except ImportError:
            resultado[modulo] = False
    ok = all(resultado.values())
    # Fora da conta do ok: o teste passa com ou sem .env/empresa.env por perto (no build não há nenhum).
    resultado['configuracao_usada'] = resumo_configuracao()
    Path(relatorio).write_text(json.dumps(resultado, indent=2, ensure_ascii=False), encoding='utf-8')
    return 0 if ok else 1


if __name__ == '__main__':
    if len(sys.argv) == 3 and sys.argv[1] == '--smoke-test':
        sys.exit(teste_rapido(sys.argv[2]))
    registrar_inicio()
    # A porta é reservada pelo próprio servidor, sem janela de disputa.
    servidor = create_server(app, host='127.0.0.1', port=0)
    threading.Thread(target=vigiar, args=(servidor,), daemon=True).start()
    threading.Timer(1.5, abrir_navegador, args=(servidor.effective_port,)).start()
    servidor.run()

#!/usr/bin/env python3
"""Acoes SEM root que a janela faz por botao (rode com python3 -B -I):

  acoes_usuario.py baixar-upstream            baixa o projeto upstream e fixa o commit revisado
  acoes_usuario.py baixar-firmware            baixa o pacote da Netac do site de origem e importa
  acoes_usuario.py importar-firmware --rar CAMINHO   extrai so os 3 .fw do .rar e confere
  acoes_usuario.py verificar-firmware         so confere tamanho e SHA-256 dos 3 .fw
  acoes_usuario.py relatorio-pos              relatorio (so leitura) depois do corte de energia

Saida: linhas de andamento no stdout e, por ultimo, UMA linha JSON {"ok": bool, "mensagem": str, ...}.
Codigo 0 quando ok, 1 quando falhou. Nenhuma acao aqui toca no SSD."""
import argparse, hashlib, http.cookiejar, json, os, re, shutil, subprocess, sys, tempfile, time, urllib.request

RAIZ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(RAIZ, "tools"))
import caminhos
FW_DIR = caminhos.fw_usuario()          # onde o firmware baixado pela pessoa fica
FW_EMBUTIDO = caminhos.FW_EMBUTIDO      # o que veio dentro do aplicativo (pode nao ter)
PACOTE = caminhos.PACOTE
UPSTREAM = caminhos.UPSTREAM
URL_UPSTREAM = "https://github.com/Egorich-print/netac-nv7000-recovery"
PIN = "7b2f464871f6c2443691114046c7689e5bba4e4d"
LOGS = caminhos.logs_usuario()
# Site de origem do pacote (terceiros). O ID do arquivo na pagina pode mudar: a conferencia que
# vale e a dos 3 .fw contra o pacote-3SJ11.json, nao a do download.
PAGINA_FW = "https://www.usbdev.ru/files/innogrit/ig5236mputility/"
DOWNLOAD_FW = "https://www.usbdev.ru/?wpfb_dl=14082"
NAVEGADOR = "Mozilla/5.0 (X11; Linux x86_64; rv:128.0) Gecko/20100101 Firefox/128.0"
SHA_VAZIO = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"


class Falha(Exception):
    """Mensagem para a pessoa, em linguagem simples."""


def diz(texto):
    print(texto, flush=True)


def comando(args, timeout=600, cwd=None):
    """Roda sem shell, repassando a saida linha a linha (a janela mostra ao vivo)."""
    try:
        p = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                             errors="replace", cwd=cwd, stdin=subprocess.DEVNULL)
    except OSError as e:
        return 127, str(e)
    linhas, fim = [], time.monotonic() + timeout
    for linha in p.stdout:
        linha = linha.rstrip()
        linhas.append(linha)
        diz("  " + linha)
        if time.monotonic() > fim:
            p.kill()
            break
    try:
        return p.wait(timeout=10), "\n".join(linhas[-40:])
    except subprocess.TimeoutExpired:
        p.kill()
        return 124, "tempo esgotado"


def pacote():
    with open(PACOTE) as f:
        return json.load(f)


def sha256(caminho):
    h = hashlib.sha256()
    with open(caminho, "rb") as f:
        for bloco in iter(lambda: f.read(1 << 20), b""):
            h.update(bloco)
    return h.hexdigest()


# ---------------------------------------------------------------- upstream
def baixar_upstream(rodar=comando):
    if caminhos.INSTALADO:
        motivo = caminhos.confere_manifesto()
        if motivo:
            raise Falha(f"O projeto upstream que vem no aplicativo não confere ({motivo}). Reinstale o aplicativo.")
        return {"mensagem": "O projeto upstream já vem no aplicativo, na versão revisada.", "commit": PIN}
    git = ["git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false"]
    if os.path.isdir(os.path.join(UPSTREAM, ".git")):
        diz("O projeto upstream já está baixado; conferindo o commit.")
    else:
        if os.path.exists(UPSTREAM):
            raise Falha("A pasta do projeto upstream existe mas está incompleta. Apague a pasta "
                        f"{UPSTREAM} e tente de novo.")
        diz("Baixando o projeto upstream (precisa de internet)...")
        cod, saida = rodar(git + ["clone", "--quiet", URL_UPSTREAM, UPSTREAM], 600)
        if cod != 0:
            shutil.rmtree(UPSTREAM, ignore_errors=True)
            raise Falha("Não consegui baixar o projeto upstream. Confira a internet e tente de novo.")
        cod, _ = rodar(git + ["-C", UPSTREAM, "checkout", "--quiet", PIN], 60)
        if cod != 0:
            raise Falha("O commit revisado não existe mais no upstream. Nada foi alterado no SSD.")
    cod, head = rodar(git + ["-C", UPSTREAM, "rev-parse", "HEAD"], 30)
    if cod != 0 or head.strip().splitlines()[-1:] != [PIN]:
        raise Falha("O projeto upstream está em outra versão. Apague a pasta vendor/netac-nv7000-recovery "
                    "e clique de novo.")
    cod, _ = rodar(git + ["-C", UPSTREAM, "diff", "--quiet", "HEAD"], 30)
    if cod != 0:
        raise Falha("Arquivos do projeto upstream foram alterados. Apague a pasta vendor/netac-nv7000-recovery "
                    "e clique de novo.")
    if not os.path.isfile(os.path.join(UPSTREAM, "tools", "recovery", "netac_pipeline.py")):
        raise Falha("O projeto upstream baixado está incompleto.")
    return {"mensagem": "Projeto upstream pronto, na versão revisada.", "commit": PIN}


# ---------------------------------------------------------------- firmware
def verificar_firmware():
    pk = pacote()
    if FW_EMBUTIDO != FW_DIR:
        dados, _ = caminhos.le_fw(FW_EMBUTIDO, pk)
        if dados:
            diz("O firmware veio dentro do aplicativo e confere.")
            return {"mensagem": "O firmware veio no aplicativo: os 3 arquivos estão certos.", "embutido": True,
                    "arquivos": [{"chave": c, "ok": True, "sha256": pk[c]["sha256"], "motivo": ""} for c in caminhos.CHAVES]}
    dados, arquivos = caminhos.le_fw(FW_DIR, pk)
    for a in arquivos:
        diz(f"{a['chave']}: {'confere' if a['ok'] else a['motivo']}")
    if not dados:
        raise Falha("O firmware ainda não está pronto: " + ", ".join(
            f"{a['chave']} ({a['motivo']})" for a in arquivos if not a["ok"]) + ".", arquivos)
    return {"mensagem": "Firmware conferido: os 3 arquivos estão certos.", "embutido": FW_DIR == FW_EMBUTIDO,
            "arquivos": arquivos}


def importar_firmware(rar, rodar=comando):
    pk = pacote()
    if not os.path.isfile(rar):
        raise Falha("Arquivo não encontrado.")
    if shutil.which("unrar") is None:
        raise Falha("Falta o programa unrar. Use o passo \"Instalar dependências\" primeiro.")
    with open(rar, "rb") as f:
        if f.read(4) != b"Rar!":
            raise Falha("Este arquivo não é um .rar (talvez seja uma página de erro do site). "
                        "Baixe de novo.")
    esperado = pk["arquivo_original"]["tamanho_bytes"]
    if os.path.getsize(rar) != esperado:
        diz(f"Aviso: o arquivo tem {os.path.getsize(rar)} bytes, e o esperado era {esperado}. "
            "Vou extrair mesmo assim; o que decide é a conferência dos 3 arquivos de firmware.")
    tmp = tempfile.mkdtemp(prefix="ig5236-rar-")
    try:
        nomes = [f"netac_3.S.J.11_external/{pk['pasta']}/{pk[c]['arquivo']}" for c in ("loader", "programmer", "rdisk")]
        diz("Extraindo só os 3 arquivos de firmware (o programa .exe do pacote não é extraído)...")
        cod, _ = rodar(["unrar", "x", "-idq", "-o+", "--", rar] + nomes + [tmp + os.sep], 300)
        if cod != 0:
            raise Falha("Não consegui extrair o arquivo: ele pode estar corrompido. Baixe de novo.")
        destino = os.path.join(FW_DIR, pk["pasta"])
        os.makedirs(destino, exist_ok=True)
        for c in ("loader", "programmer", "rdisk"):
            origem = os.path.join(tmp, "netac_3.S.J.11_external", pk["pasta"], pk[c]["arquivo"])
            if not os.path.isfile(origem) or os.path.islink(origem):
                raise Falha(f"O pacote não tem o arquivo {c} esperado: este não é o pacote certo.")
            if sha256(origem) != pk[c]["sha256"]:
                raise Falha(f"O arquivo {c} do pacote não confere com o esperado. Nada foi copiado.")
        for c in ("loader", "programmer", "rdisk"):
            final = os.path.join(destino, pk[c]["arquivo"])
            if os.path.lexists(final):
                os.chmod(final, 0o644) if not os.path.islink(final) else None
                os.unlink(final)
            shutil.copyfile(os.path.join(tmp, "netac_3.S.J.11_external", pk["pasta"], pk[c]["arquivo"]), final)
            os.chmod(final, 0o444)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    r = verificar_firmware()
    r["mensagem"] = "Firmware importado e conferido."
    return r


def baixar_firmware(abrir=None, rodar=comando, pagina=PAGINA_FW, url=DOWNLOAD_FW):
    """Faz o que um navegador faria: abre a pagina (cookie) e baixa com a pagina como referencia.
    Salva numa pasta nova e vazia; depois so extrai os 3 .fw e confere."""
    if abrir is None:
        jar = http.cookiejar.CookieJar()
        abrir = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar)).open
    cab = {"User-Agent": NAVEGADOR}
    pasta = tempfile.mkdtemp(prefix="ig5236-download-")
    destino = os.path.join(pasta, "netac_3.S.J.11_external.rar")
    try:
        diz("Abrindo a página de origem do pacote...")
        try:
            abrir(urllib.request.Request(pagina, headers=cab), timeout=60).read()
            resp = abrir(urllib.request.Request(url, headers=dict(cab, Referer=pagina)), timeout=60)
        except OSError as e:
            raise Falha("Não consegui falar com o site do pacote (sem internet, ou site fora do ar). "
                        f"Tente mais tarde ou escolha um .rar que você já tenha. Detalhe: {e}")
        total = int(resp.headers.get("Content-Length") or 0)
        diz(f"Baixando ({total // (1 << 20)} MB)..." if total else "Baixando...")
        feito, ultimo = 0, 0
        with open(destino, "wb") as f:
            while True:
                try:
                    bloco = resp.read(1 << 16)
                except OSError as e:
                    raise Falha(f"O download caiu no meio. Tente de novo. Detalhe: {e}")
                if not bloco:
                    break
                f.write(bloco)
                feito += len(bloco)
                if feito > 200 << 20:
                    raise Falha("O site mandou um arquivo grande demais: não é o pacote certo.")
                if total and feito * 10 // total != ultimo:
                    ultimo = feito * 10 // total
                    diz(f"PROGRESSO {feito * 100 // total}%")
        with open(destino, "rb") as f:
            inicio = f.read(512)
        if not inicio.startswith(b"Rar!"):
            raise Falha("O site respondeu com uma página de erro em vez do arquivo (problema conhecido "
                        "do servidor). Tente mais tarde, ou baixe pela página e escolha o arquivo.")
        r = importar_firmware(destino, rodar)
        r["mensagem"] = "Firmware baixado, importado e conferido."
        return r
    finally:
        shutil.rmtree(pasta, ignore_errors=True)


# ---------------------------------------------------------------- pos-recuperacao
def relatorio_pos(sysfs="/sys"):
    import diagnostico
    devs = diagnostico.dispositivos(sysfs, "/dev", "/proc")
    linhas, sucesso, achados = [], False, []
    if not devs:
        linhas.append("Nenhum SSD InnoGrit apareceu. Confira se ele está no slot e se a energia foi "
                      "religada.")
    for d in devs:
        cap = max((b.get("tamanho_bytes") or 0 for b in d.get("blocos") or ()), default=0)
        bom = d["id"] == "1dbe:5236" and cap > 1_500_000_000_000
        sucesso = sucesso or bom
        achados.append(dict(d, recuperado=bom))
        linhas.append(f"{d['endereco']}: ID {d['id']}, driver {d['driver'] or 'nenhum'}, "
                      f"capacidade {cap / 1e12:.2f} TB, modelo {d.get('modelo') or '?'}, "
                      f"firmware {d.get('firmware_rev') or '?'}")
        if d["id"] == "1dbe:5636":
            linhas.append("  Ainda em ROM mode (~2 GB). Se a gravação terminou, a energia não foi cortada "
                          "de verdade: desligue, tire da tomada (ou desligue a chave da fonte) por 30 s e ligue.")
        elif d["driver"] == "vfio-pci":
            linhas.append("  Ainda ligado ao VFIO: use \"Devolver ao driver nvme\".")
        elif bom:
            linhas.append("  Recuperado: o SSD voltou com a capacidade inteira.")
    texto = "\n".join(linhas)
    os.makedirs(LOGS, exist_ok=True)
    arquivo = os.path.join(LOGS, time.strftime("pos-recuperacao-%Y%m%d-%H%M%S.txt"))
    with open(arquivo, "w") as f:
        f.write(texto + "\n")
    for l in linhas:
        diz(l)
    return {"mensagem": "O SSD foi recuperado." if sucesso else "O SSD ainda não aparece recuperado.",
            "sucesso": sucesso, "texto": texto, "arquivo": arquivo, "dispositivos": achados}


def main(argv=None):
    a = argparse.ArgumentParser(description="Acoes sem root da recuperacao IG5236 (usadas pela janela).")
    sub = a.add_subparsers(dest="acao", required=True)
    for nome in ("baixar-upstream", "baixar-firmware", "verificar-firmware", "relatorio-pos"):
        sub.add_parser(nome)
    sub.add_parser("importar-firmware").add_argument("--rar", required=True)
    a = a.parse_args(argv)
    extra = {}
    try:
        if os.geteuid() == 0:
            raise Falha("Esta ação não deve rodar como root.")
        r = {"baixar-upstream": baixar_upstream,
             "baixar-firmware": baixar_firmware,
             "verificar-firmware": verificar_firmware,
             "relatorio-pos": relatorio_pos,
             "importar-firmware": lambda: importar_firmware(a.rar)}[a.acao]()
        r = dict(r, ok=True)
    except Falha as e:
        if len(e.args) > 1:
            extra["arquivos"] = e.args[1]
        r = dict(extra, ok=False, mensagem=str(e.args[0]))
    except (OSError, ValueError, KeyError) as e:
        r = {"ok": False, "mensagem": f"Erro inesperado: {e}"}
    print(json.dumps(r, ensure_ascii=False), flush=True)
    return 0 if r["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())

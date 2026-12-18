#!/usr/bin/env python3
"""Gera o pacote .deb do aplicativo (instala em /usr/lib/ig5236, tudo do root).

  python3 -B -I tools/empacotar.py [--sem-firmware] [--saida dist/]

Por padrao o firmware (os 3 .fw conferidos em firmware/) vai DENTRO do pacote, e o aplicativo
instalado nao precisa baixar nada. O firmware e da InnoGrit/Netac: um pacote com ele e para uso
proprio, neste computador. Nao publique esse .deb (GitHub, releases, sites). A pasta dist/ fica
fora do git. Para um pacote que pode ser distribuido, use --sem-firmware.

Nao precisa de root: o dpkg-deb --root-owner-group grava tudo como root:root no pacote."""
import argparse, hashlib, io, json, os, shutil, subprocess, sys, tarfile, tempfile, time

RAIZ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(RAIZ, "tools"))
import caminhos

NOME = "ig5236-recuperacao"
APP_ID = "io.github.opoeta.RecuperacaoIG5236"
DESTINO = "/usr/lib/ig5236"
PIN = "7b2f464871f6c2443691114046c7689e5bba4e4d"
FORA_DO_PACOTE = {"empacotar.py"}
DEPENDE = ("python3 (>= 3.10), python3-gi, gir1.2-gtk-4.0, gir1.2-adw-1 (>= 1.5), pkexec | policykit-1, "
           "systemd, util-linux, kmod, pciutils, nvme-cli, smartmontools, f3, parted, e2fsprogs, fio")

LANCADOR = f"""#!/bin/sh
exec /usr/bin/python3 -B -I {DESTINO}/tools/janela.py "$@"
"""
ROOT_HELPER = f"""#!/usr/bin/python3 -BI
# Alvo do pkexec (politica {APP_ID}.root). So repassa os argumentos ao acoes_root.py instalado.
import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(os.path.realpath(__file__)), "tools"))
import acoes_root
sys.exit(acoes_root.main())
"""
POLITICA = f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE policyconfig PUBLIC "-//freedesktop//DTD PolicyKit Policy Configuration 1.0//EN"
 "http://www.freedesktop.org/standards/PolicyKit/1/policyconfig.dtd">
<policyconfig>
  <vendor>Recuperação de SSD IG5236</vendor>
  <action id="{APP_ID}.root">
    <description>Ações de administrador da recuperação do SSD IG5236</description>
    <message>A recuperação do SSD precisa da sua senha para preparar e gravar o SSD</message>
    <icon_name>{APP_ID}</icon_name>
    <defaults>
      <allow_any>auth_admin</allow_any>
      <allow_inactive>auth_admin</allow_inactive>
      <allow_active>auth_admin_keep</allow_active>
    </defaults>
    <annotate key="org.freedesktop.policykit.exec.path">{DESTINO}/ig5236-root</annotate>
  </action>
</policyconfig>
"""
DESKTOP = f"""[Desktop Entry]
Type=Application
Name=Recuperação de SSD IG5236
Comment=Recupera SSDs InnoGrit IG5236 presos em ROM mode (~2 GB)
Exec={NOME}
Icon={APP_ID}
Terminal=false
StartupNotify=true
Categories=System;
Keywords=SSD;NVMe;InnoGrit;Netac;firmware;recuperação;
"""
POSTINST = """#!/bin/sh
set -e
if [ "$1" = configure ]; then
    install -d -m 0755 -o root -g root /var/log/ig5236 /var/lib/ig5236
fi
"""
POSTRM = """#!/bin/sh
set -e
if [ "$1" = purge ]; then
    rm -rf /var/lib/ig5236 /var/log/ig5236
fi
"""


class Erro(Exception):
    pass


def roda(args, **k):
    r = subprocess.run(args, capture_output=True, **k)
    if r.returncode != 0:
        raise Erro(f"{' '.join(args[:3])}... falhou: {r.stderr.decode(errors='replace').strip()}")
    return r.stdout


def poe(base, caminho, conteudo, modo=0o644):
    destino = os.path.join(base, caminho.lstrip("/"))
    os.makedirs(os.path.dirname(destino), exist_ok=True)
    with open(destino, "wb") as f:
        f.write(conteudo.encode() if isinstance(conteudo, str) else conteudo)
    os.chmod(destino, modo)


def upstream(base):
    """Copia o upstream exatamente no commit revisado (git archive: sem .git e sem sobras) e devolve
    o manifesto com o SHA-256 de cada arquivo."""
    up = caminhos.UPSTREAM
    if not os.path.isdir(os.path.join(up, ".git")):
        raise Erro("O upstream não foi baixado (use \"Baixar o projeto upstream\" na janela).")
    tar = roda(["git", "-c", "core.fsmonitor=false", "-C", up, "archive", "--format=tar", PIN])
    destino = os.path.join(base, DESTINO.lstrip("/"), "vendor", "netac-nv7000-recovery")
    arquivos = {}
    with tarfile.open(fileobj=io.BytesIO(tar)) as t:
        for m in t.getmembers():
            if not m.isfile():
                continue  # (diretorios sao criados; links nao entram)
            dados = t.extractfile(m).read()
            poe(destino, m.name, dados, 0o755 if m.mode & 0o111 else 0o644)
            arquivos[m.name] = hashlib.sha256(dados).hexdigest()
    if "tools/recovery/netac_pipeline.py" not in arquivos:
        raise Erro("O upstream no commit revisado não tem tools/recovery/netac_pipeline.py.")
    return {"commit": PIN, "arquivos": arquivos}


def gerar(com_firmware=True, saida=os.path.join(RAIZ, "dist"), versao=None):
    versao = versao or time.strftime("1.0.%Y%m%d%H%M")
    base = tempfile.mkdtemp(prefix="ig5236-pacote-")
    try:
        lib = os.path.join(base, DESTINO.lstrip("/"))
        for nome in sorted(os.listdir(caminhos.TOOLS)):
            if nome.endswith(".py") and nome not in FORA_DO_PACOTE:
                with open(os.path.join(caminhos.TOOLS, nome), "rb") as f:
                    poe(lib, f"tools/{nome}", f.read())
        ilus = os.path.join(caminhos.TOOLS, "ilustracoes")
        for nome in sorted(os.listdir(ilus)):
            if nome.endswith(".svg"):
                with open(os.path.join(ilus, nome), "rb") as f:
                    poe(lib, f"tools/ilustracoes/{nome}", f.read())
        manifesto = upstream(base)
        poe(lib, "vendor/manifesto-upstream.json", json.dumps(manifesto, indent=1, sort_keys=True))
        with open(caminhos.PACOTE, "rb") as f:
            poe(lib, "firmware/pacote-3SJ11.json", f.read())
        embutido = False
        if com_firmware:
            pk = caminhos.pacote()
            dados, rel = caminhos.le_fw(caminhos.FW_EMBUTIDO, pk)
            if not dados:
                raise Erro("O firmware em firmware/ não está completo ou não confere: " +
                           ", ".join(f"{r['chave']} ({r['motivo']})" for r in rel if not r["ok"]) +
                           ". Obtenha o firmware primeiro ou gere com --sem-firmware.")
            for c, b in dados.items():
                poe(lib, f"firmware/{pk['pasta']}/{pk[c]['arquivo']}", b)
            embutido = True
        poe(lib, "INSTALADO", f"{versao}\n")
        poe(lib, "ig5236-root", ROOT_HELPER, 0o755)
        poe(base, f"/usr/bin/{NOME}", LANCADOR, 0o755)
        poe(base, f"/usr/share/polkit-1/actions/{APP_ID}.policy", POLITICA)
        poe(base, f"/usr/share/applications/{APP_ID}.desktop", DESKTOP)
        with open(os.path.join(ilus, "icone.svg"), "rb") as f:
            poe(base, f"/usr/share/icons/hicolor/scalable/apps/{APP_ID}.svg", f.read())
        with open(os.path.join(RAIZ, "LICENSE")) as f:
            licenca = f.read()
        with open(os.path.join(caminhos.UPSTREAM, "LICENSE")) as f:
            licenca_up = f.read()
        aviso_fw = ("\nFirmware: este pacote INCLUI arquivos de firmware da InnoGrit/Netac, obtidos pelo usuario,\n"
                    "para uso próprio neste computador. Não redistribua este pacote.\n" if embutido else
                    "\nFirmware: não incluído. O aplicativo baixa o pacote da fonte e confere os arquivos.\n")
        poe(base, f"/usr/share/doc/{NOME}/copyright",
            f"Aplicativo (recuperacao-ssd-ig5236):\n\n{licenca}\n\nUpstream (netac-nv7000-recovery, "
            f"commit {PIN}):\n\n{licenca_up}{aviso_fw}")
        tamanho = sum(os.path.getsize(os.path.join(d, a)) for d, _, fs in os.walk(base) for a in fs) // 1024 + 1
        descricao = ("Recuperacao de SSD InnoGrit IG5236 preso em ROM mode\n"
                     " Aplicativo grafico que diagnostica, prepara e grava o firmware de SSDs NVMe\n"
                     " InnoGrit IG5236 (MN-5236, ~2 GB) por VFIO, com simulacao e registros.\n" +
                     (" Este pacote inclui o firmware: uso próprio, não redistribua.\n" if embutido else ""))
        poe(base, "DEBIAN/control",
            f"Package: {NOME}\nVersion: {versao}\nArchitecture: all\nMaintainer: opoeta <3449795+opoeta@users.noreply.github.com>\n"
            f"Installed-Size: {tamanho}\nSection: admin\nPriority: optional\nDepends: {DEPENDE}\n"
            + ("" if embutido else "Recommends: unrar\n") + f"Description: {descricao}")
        poe(base, "DEBIAN/postinst", POSTINST, 0o755)
        poe(base, "DEBIAN/postrm", POSTRM, 0o755)
        os.chmod(base, 0o755)  # a raiz do pacote vira "/" na instalacao
        for d, pastas, _ in os.walk(base):
            for p in pastas:
                os.chmod(os.path.join(d, p), 0o755)
        os.makedirs(saida, exist_ok=True)
        arquivo = os.path.join(saida, f"{NOME}_{versao}_all{'-com-firmware' if embutido else ''}.deb")
        roda(["dpkg-deb", "--root-owner-group", "-Zxz", "--build", base, arquivo])
        return {"arquivo": arquivo, "versao": versao, "firmware": embutido}
    finally:
        shutil.rmtree(base, ignore_errors=True)


def main(argv=None):
    a = argparse.ArgumentParser(description="Gera o pacote .deb do aplicativo.")
    a.add_argument("--sem-firmware", action="store_true", help="pacote que pode ser distribuido")
    a.add_argument("--saida", default=os.path.join(RAIZ, "dist"))
    a = a.parse_args(argv)
    try:
        r = gerar(not a.sem_firmware, a.saida)
        print(f"Pacote gerado: {r['arquivo']}" + (" (com firmware: uso próprio, não publique)" if r["firmware"] else ""))
        r = dict(r, ok=True, mensagem="Pacote gerado.")
    except (Erro, OSError, ValueError, KeyError) as e:
        r = {"ok": False, "mensagem": f"Não consegui gerar o pacote: {e}"}
    print(json.dumps(r, ensure_ascii=False), flush=True)
    return 0 if r["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())

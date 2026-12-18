#!/usr/bin/env python3
"""Diagnóstico SOMENTE LEITURA da máquina e do SSD InnoGrit IG5236, antes da recuperação.

Uso:
  python3 tools/diagnostico.py          -> relatório em texto
  python3 tools/diagnostico.py --json   -> o mesmo em JSON (itens, dispositivos, resumo)
Como módulo (é o que a janela usa):
  ITENS                 lista de (id, titulo), na ordem em que aparecem
  rodar(...)            lista de dicts {"id","titulo","estado","detalhe","correcao"}
  dispositivos(...)     lista dos dispositivos InnoGrit (vendor 1dbe) vistos no barramento PCI
  resumo(itens)         uma frase: "Pronto para recuperar" ou o que falta

Regras deste arquivo:
  - NÃO precisa de root e NÃO escreve em lugar nenhum: só lê /sys, /proc, /dev e /boot. Não carrega
    módulo, não faz bind/unbind e não abre o dispositivo. O único programa chamado é o git (leitura,
    com tempo limite), para conferir o upstream.
  - Nenhuma função pública levanta exceção: o que não der para ler vira um item "aviso"/"erro".
  - Os caminhos (sysfs, dev, proc, boot) são parâmetros para os testes montarem uma árvore falsa.
  - "titulo" e "detalhe" aparecem na janela, para leigos: português simples, sem comandos nem nomes
    de scripts. Comandos só em "correcao" (que a janela não mostra)."""
import glob, hashlib, json, os, re, shutil, subprocess, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # com python3 -I

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
VENDOR = 0x1DBE
ID_ROM = 0x5636    # ROM mode visto ate hoje ("NVMe DC SSD IG5636")
ID_NORMAL = 0x5236  # firmware completo
KERNEL_MIN = (6, 6)
PIN_PADRAO = "7b2f464871f6c2443691114046c7689e5bba4e4d"
HASH_VAZIO = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
EFI_SECUREBOOT = "firmware/efi/efivars/SecureBoot-8be4df61-93ca-11d2-aa0d-00e098032b8c"
T_GIT = 1.5  # segundos, por chamada do git

ITENS = [
    ("kernel", "Versão do sistema (Linux 6.6 ou mais novo)"),
    ("iommu", "IOMMU da placa-mãe (VT-d / AMD-Vi)"),
    ("vfio_cdev", "Acesso direto a dispositivos (VFIO)"),
    ("iommufd", "Acesso direto ao SSD"),
    ("dispositivo", "SSD InnoGrit"),
    ("driver", "Preparo do SSD"),
    ("montagem", "Uso do SSD pelo sistema"),
    ("firmware", "Arquivos de firmware"),
    ("upstream", "Projeto de base"),
    ("secure_boot", "Secure Boot"),
    ("energia", "Energia"),
    ("programas", "Programas necessários"),
    ("python", "Python 3"),
    ("interface", "Componentes da janela (GTK 4, libadwaita)"),
]
_TITULOS = dict(ITENS)
_which = shutil.which  # os testes trocam


# ---------------------------------------------------------------- leitura
def _le(caminho, limite=1 << 16):
    """Texto do arquivo sem espacos nas pontas, ou None se nao der para ler."""
    try:
        with open(caminho, "rb") as f:
            return f.read(limite).decode("utf-8", "replace").strip()
    except (OSError, ValueError):
        return None


def _lista(caminho):
    try:
        return sorted(os.listdir(caminho))
    except OSError:
        return []


def _hex(txt):
    try:
        return int(txt, 16)
    except (TypeError, ValueError):
        return None


def _alvo(link):
    """Nome do destino de um link simbolico (ex.: driver -> .../drivers/nvme), ou None."""
    try:
        return os.path.basename(os.readlink(link))
    except OSError:
        return None


def _item(id_, estado, detalhe, correcao=None):
    return {"id": id_, "titulo": _TITULOS.get(id_, id_), "estado": estado,
            "detalhe": detalhe, "correcao": correcao}


def _release(proc):
    r = _le(os.path.join(proc, "sys/kernel/osrelease"))
    if not r and os.path.abspath(proc) == "/proc":
        r = os.uname().release
    return r or ""


def _config_kernel(boot, proc):
    """Opcoes CONFIG_ do kernel em uso ({} se /boot/config-<versao> nao existe ou nao pode ser lido)."""
    txt = _le(os.path.join(boot, "config-" + _release(proc)), limite=1 << 22)
    if txt is None:
        return None
    return dict(re.findall(r"^(CONFIG_\w+)=(\S+)$", txt, re.M))


# ---------------------------------------------------------------- dispositivos
def _desescapa(s):
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), s)


def _montagens(proc):
    """({major:minor: [pontos]}, {nome do bloco: [pontos]}) a partir de mountinfo e swaps.
    Devolve None se o mountinfo nao puder ser lido (ai nao da para afirmar que nada esta montado)."""
    txt = _le(os.path.join(proc, "self/mountinfo"), limite=1 << 22)
    if txt is None:
        txt = _le(os.path.join(proc, "mounts"), limite=1 << 22)
        if txt is None:
            return None
        por_nome = {}
        for linha in txt.splitlines():
            c = linha.split()
            if len(c) >= 2 and c[0].startswith("/dev/"):
                por_nome.setdefault(os.path.basename(c[0]), []).append(_desescapa(c[1]))
        return {}, por_nome
    por_num, por_nome = {}, {}
    for linha in txt.splitlines():
        antes, sep, depois = linha.partition(" - ")
        a, d = antes.split(), depois.split()
        if not sep or len(a) < 5:
            continue
        ponto = _desescapa(a[4])
        por_num.setdefault(a[2], []).append(ponto)
        if len(d) >= 2 and d[1].startswith("/dev/"):
            por_nome.setdefault(os.path.basename(_desescapa(d[1])), []).append(ponto)
    for linha in (_le(os.path.join(proc, "swaps")) or "").splitlines()[1:]:
        c = linha.split()
        if c and c[0].startswith("/dev/"):
            por_nome.setdefault(os.path.basename(c[0]), []).append("[swap]")
    return por_num, por_nome


def _blocos(sysfs, ctrl_dir, mont):
    """Blocos (namespaces, particoes e o que esta em cima deles: LUKS, LVM) de um controlador nvme."""
    classe = os.path.join(sysfs, "class/block")
    todos = _lista(classe)
    nomes = []
    for e in _lista(ctrl_dir):
        m = re.fullmatch(r"(nvme\d+)(?:c\d+)?(n\d+)", e)  # nvme0n1, ou nvme0c0n1 com multipath
        if not m:
            continue
        ns = m.group(1) + m.group(2)
        nomes.append(ns)
        nomes += [b for b in todos if re.fullmatch(re.escape(ns) + r"p\d+", b)]
    fila, vistos = list(nomes), set()
    while fila:  # holders: dm-crypt, LVM, md em cima da particao
        n = fila.pop(0)
        if n in vistos:
            continue
        vistos.add(n)
        for h in _lista(os.path.join(classe, n, "holders")):
            if h not in vistos and h not in nomes:
                nomes.append(h)
                fila.append(h)
    saida = []
    for n in dict.fromkeys(nomes):
        pontos = []
        if mont is not None:
            num = _le(os.path.join(classe, n, "dev"))
            pontos = list(dict.fromkeys(mont[0].get(num, []) + mont[1].get(n, [])))
        try:
            tam = int(_le(os.path.join(classe, n, "size"))) * 512
        except (TypeError, ValueError):
            tam = None
        saida.append({"nome": n, "tamanho_bytes": tam, "montagens": pontos})
    return saida


def _dispositivos(sysfs, dev, proc):
    base = os.path.join(sysfs, "bus/pci/devices")
    mont = None
    achados = []
    for end in _lista(base):
        d = os.path.join(base, end)
        if _hex(_le(os.path.join(d, "vendor"))) != VENDOR:
            continue
        if not achados:
            mont = _montagens(proc)
        did = _hex(_le(os.path.join(d, "device")))
        porta = os.path.basename(os.path.dirname(os.path.realpath(d)))
        if not re.fullmatch(r"[0-9a-fA-F]{4}:[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.[0-7]", porta):
            porta = None
        ctrls = _lista(os.path.join(d, "nvme"))
        ctrl = ctrls[0] if ctrls else None
        cdir = os.path.join(d, "nvme", ctrl) if ctrl else None
        blocos = _blocos(sysfs, cdir, mont) if cdir else []
        vfs = _lista(os.path.join(d, "vfio-dev"))
        cdev = os.path.join(dev, "vfio/devices", vfs[0]) if vfs else None
        grupo = _alvo(os.path.join(d, "iommu_group"))
        driver = _alvo(os.path.join(d, "driver"))
        ps = (_le(os.path.join(d, "power_state")) or "").lower()
        # Firmware travado: fora do ROM mode, sem driver, com o driver nvme carregado (ele tentou ligar
        # o SSD no boot e desistiu: "Device not ready"). Este metodo nao alcanca esse SSD.
        travado = (did != ID_ROM and driver is None and ps not in ("d3cold", "unknown")
                   and os.path.isdir(os.path.join(sysfs, "module", "nvme")))
        achados.append({
            "endereco": end,
            "id": "%04x:%s" % (VENDOR, "%04x" % did if did is not None else "????"),
            "driver": _alvo(os.path.join(d, "driver")),
            "rom_mode": did == ID_ROM,
            "travado": travado,
            "porta": porta,
            "power_state": _le(os.path.join(d, "power_state")),
            "grupo_iommu": grupo,
            "grupo_iommu_outros": [x for x in _lista(os.path.join(d, "iommu_group/devices")) if x != end],
            "nvme": ctrl,
            "modelo": _le(os.path.join(cdir, "model")) if cdir else None,
            "serial": _le(os.path.join(cdir, "serial")) if cdir else None,
            "firmware_rev": _le(os.path.join(cdir, "firmware_rev")) if cdir else None,
            "blocos": blocos,
            "montado": any(b["montagens"] for b in blocos),
            "montagens_conferidas": mont is not None,
            "cdev": cdev,
            "cdev_existe": bool(cdev) and os.path.exists(cdev),
        })
    return achados


def dispositivos(sysfs="/sys", dev="/dev", proc="/proc"):
    """Dispositivos InnoGrit (vendor 1dbe) no barramento PCI. Cada um:
      endereco (PCI), id ("1dbe:5636"), driver (nome ou None), rom_mode (bool), porta (ponte acima),
      power_state, grupo_iommu, grupo_iommu_outros, nvme (ex.: "nvme1" ou None), modelo, serial,
      firmware_rev, blocos [{"nome","tamanho_bytes","montagens":[...]}], montado (bool),
      montagens_conferidas (False se /proc/self/mountinfo nao pode ser lido),
      travado (fora do ROM mode, sem driver e com o nvme carregado: o firmware nao fica pronto),
      cdev ("/dev/vfio/devices/vfioN" ou None) e cdev_existe."""
    try:
        return _dispositivos(sysfs, dev, proc)
    except Exception:  # nunca derruba a janela
        return []


def _discos_usb(sysfs):
    """Discos ligados por USB (um adaptador USB-NVMe aparece assim, e nao serve para este metodo)."""
    saida = []
    for n in _lista(os.path.join(sysfs, "block")):
        caminho = os.path.realpath(os.path.join(sysfs, "block", n))
        if re.search(r"/usb\d+/", caminho):
            modelo = _le(os.path.join(sysfs, "block", n, "device/model")) or "?"
            saida.append("%s (%s)" % (n, modelo))
    return saida


# ---------------------------------------------------------------- itens
def _i_kernel(c):
    rel = _release(c["proc"])
    m = re.match(r"(\d+)\.(\d+)", rel)
    if not m:
        return _item("kernel", "aviso", "Não consegui descobrir a versão do sistema (kernel Linux).",
                     "Confira com: uname -r")
    if (int(m.group(1)), int(m.group(2))) >= KERNEL_MIN:
        return _item("kernel", "ok", "O sistema é recente o bastante (kernel %s)." % rel)
    return _item("kernel", "erro", "Este sistema é antigo demais para a recuperação (kernel %s; precisa do 6.6 "
                 "ou mais novo)." % rel,
                 "Atualize o sistema ou use um pendrive Live recente (ex.: Ubuntu 24.04).")


def _i_iommu(c):
    grupos = len(_lista(os.path.join(c["sysfs"], "kernel/iommu_groups")))
    unidades = _lista(os.path.join(c["sysfs"], "class/iommu"))
    if not grupos:
        cmd = _le(os.path.join(c["proc"], "cmdline")) or ""
        extra = ""
        if re.search(r"\b(intel_iommu|amd_iommu|iommu)=off\b", cmd):
            extra = " A linha de comando do kernel desliga o IOMMU (%s): remova essa opção." % \
                    re.search(r"\b(intel_iommu|amd_iommu|iommu)=off\b", cmd).group(0)
        return _item("iommu", "erro", "O IOMMU está desligado. É um recurso da placa-mãe de que o aplicativo "
                     "precisa para falar direto com o SSD.",
                     "Ative VT-d (Intel) ou AMD-Vi/IOMMU/SVM (AMD) na BIOS. Em Intel com kernel antigo, "
                     "acrescente intel_iommu=on na linha de comando do kernel." + extra)
    det = "O IOMMU está ligado (%d grupos%s)." % (grupos, ": " + ", ".join(unidades) if unidades else "")
    for d in c["devs"]:
        if not d["grupo_iommu"]:
            return _item("iommu", "erro", det + " Mas o SSD (%s) ficou fora do controle do IOMMU neste "
                         "slot." % d["endereco"],
                         "Confira o IOMMU na BIOS e tente outro slot M.2/PCIe.")
        if d["grupo_iommu_outros"]:
            return _item("iommu", "aviso", det + " Neste slot, o SSD (%s) divide o grupo %s com outro "
                         "dispositivo (%s). Se a recuperação não conseguir abrir o SSD, mude-o de slot." % (
                             d["endereco"], d["grupo_iommu"], ", ".join(d["grupo_iommu_outros"])),
                "O VFIO exige o grupo inteiro livre. Se a abertura falhar, use outro slot M.2/PCIe.")
    return _item("iommu", "ok", det)


def _i_vfio_cdev(c):
    cfg = c["config"]
    if os.path.isdir(os.path.join(c["dev"], "vfio/devices")):
        return _item("vfio_cdev", "ok", "O acesso direto a dispositivos está disponível e já em uso (VFIO cdev).")
    if cfg is None:
        return _item("vfio_cdev", "aviso", "Não consegui conferir se este sistema tem o acesso direto a "
                     "dispositivos (VFIO cdev; falta o arquivo /boot/config-%s)." % _release(c["proc"]),
                     "Confira: zgrep VFIO_DEVICE_CDEV /proc/config.gz (precisa ser =y).")
    if cfg.get("CONFIG_VFIO_DEVICE_CDEV") != "y":
        return _item("vfio_cdev", "erro", "Este sistema não tem o acesso direto a dispositivos de que o "
                     "aplicativo precisa (VFIO cdev: CONFIG_VFIO_DEVICE_CDEV desligado).",
                     "Use um kernel 6.6+ de distribuição recente (ex.: Ubuntu 24.04).")
    if cfg.get("CONFIG_VFIO_PCI") not in ("y", "m"):
        return _item("vfio_cdev", "erro", "Este sistema não tem o driver de acesso direto a dispositivos de que "
                     "o aplicativo precisa (vfio-pci: CONFIG_VFIO_PCI ausente).",
                     "Use um kernel de distribuição recente (ex.: Ubuntu 24.04).")
    return _item("vfio_cdev", "ok", "O sistema tem o acesso direto a dispositivos (VFIO cdev: "
                 "CONFIG_VFIO_DEVICE_CDEV=y, CONFIG_VFIO_PCI=%s)." % cfg["CONFIG_VFIO_PCI"])


def _i_iommufd(c):
    if os.path.exists(os.path.join(c["dev"], "iommu")):
        return _item("iommufd", "ok", "O acesso direto ao SSD está ativo (/dev/iommu existe).")
    cfg = c["config"]
    op = (cfg or {}).get("CONFIG_IOMMUFD")
    if os.path.isdir(os.path.join(c["sysfs"], "module/iommufd")):
        return _item("iommufd", "erro", "O módulo que o aplicativo usa para falar com o SSD está ativo, mas o "
                     "sistema não criou o acesso a ele (módulo iommufd carregado, sem /dev/iommu).",
                     "Confira o udev/devtmpfs: ls -l /dev/iommu ; sudo dmesg | grep -i iommufd")
    if op in ("m", "y"):
        return _item("iommufd", "aviso", "O módulo que o aplicativo usa para falar com o SSD ainda não está "
                     "ativo. Use o botão Ativar. (Módulo iommufd, CONFIG_IOMMUFD=%s.)" % op,
                     "Use o botão Ativar no aplicativo. No terminal: sudo modprobe iommufd")
    if cfg is None:
        return _item("iommufd", "aviso", "O módulo que o aplicativo usa para falar com o SSD não está ativo, e "
                     "não consegui conferir se este sistema o tem. Tente o botão Ativar. (Módulo iommufd.)",
                     "Use o botão Ativar no aplicativo. No terminal: sudo modprobe iommufd")
    return _item("iommufd", "erro", "Este sistema não tem o módulo que o aplicativo usa para falar com o SSD "
                 "(iommufd: CONFIG_IOMMUFD ausente).",
                 "Use um kernel 6.6+ de distribuição recente (ex.: Ubuntu 24.04).")


def _descreve(d):
    extra = " %s" % d["modelo"] if d["modelo"] else ""
    return "%s [%s]%s" % (d["endereco"], d["id"], extra)


def _i_dispositivo(c):
    devs = c["devs"]
    if not devs:
        det = "Nenhum SSD InnoGrit encontrado neste computador."
        cor = ("Desligue o computador, encaixe o SSD num slot M.2 da placa-mãe (ou num adaptador PCIe para "
               "M.2) e ligue de novo. Confira com: lspci -nn -d 1dbe:")
        usb = _discos_usb(c["sysfs"])
        if usb:
            det += (" Há disco ligado por USB (%s), mas adaptador USB não serve: o SSD precisa estar "
                    "encaixado na placa-mãe." % ", ".join(usb))
            cor = "Adaptador USB-NVMe NÃO serve: o método acessa o SSD direto pelo PCIe. " + cor
        else:
            cor += "   (adaptador USB-NVMe não serve)"
        return _item("dispositivo", "erro", det, cor)
    if len(devs) > 1:
        return _item("dispositivo", "aviso", "Há mais de um dispositivo InnoGrit neste computador: %s. "
                     "Confira qual deles é o SSD a recuperar." % ", ".join(_descreve(d) for d in devs),
                     "Deixe só o SSD a recuperar, ou escolha o SSD certo no aplicativo. No terminal: defina "
                     "NETAC_DEV=<endereço PCI>.")
    d = devs[0]
    porta = ", porta %s" % d["porta"] if d["porta"] else ""
    if d.get("travado"):
        return _item("dispositivo", "erro", TRAVADO + " (%s%s, sem driver: o sistema tentou usar o SSD e "
                     "ele não ficou pronto.)" % (_descreve(d), porta),
                     "Corte a energia: desligue, tire da tomada por 30 s e ligue. Se continuar assim, force o ROM "
                     "mode com o jumper na placa do SSD (botão Como fazer o jumper, no alto desta página).")
    if d["rom_mode"]:
        return _item("dispositivo", "ok", "SSD encontrado, em modo de recuperação (%s em ROM mode%s)." %
                     (_descreve(d), porta))
    if d["id"].endswith("%04x" % ID_NORMAL):
        return _item("dispositivo", "aviso", "Este SSD tem a identificação do firmware completo, e não a do modo de "
                     "recuperação (ROM mode). Se ele não aparecia como disco, o firmware dele pode estar travado: a "
                     "verificação confirma, sem gravar nada. (%s%s; o ROM mode é 1dbe:5636.)" % (_descreve(d), porta),
                     "O disco provavelmente JÁ está com firmware. Confira com: sudo nvme list. "
                     "Se mostra a capacidade real, este guia não se aplica.")
    return _item("dispositivo", "aviso", "O SSD encontrado tem uma identificação diferente da esperada. "
                 "(%s%s; o ROM mode visto até hoje é 1dbe:5636.)" % (_descreve(d), porta),
                 "Não prossiga sem ter certeza do que é este dispositivo.")


TRAVADO = ("Este SSD não ficou pronto ao ligar: o firmware dele trava ao iniciar. Ele não está em modo de "
           "recuperação (ROM mode), e este aplicativo só recupera a partir desse modo. Corte a energia "
           "(desligue, tire da tomada por 30 segundos e ligue) e verifique de novo. Se continuar assim, "
           "o caminho é forçar o ROM mode com o jumper na placa do SSD.")

_PIOR = {"ok": 0, "info": 1, "aviso": 2, "erro": 3}


def _junta(id_, partes):
    """Varios dispositivos: fica o pior estado; os detalhes sao concatenados."""
    pior = max(partes, key=lambda p: _PIOR[p[0]])
    cors = list(dict.fromkeys(p[2] for p in partes if p[2]))
    return _item(id_, pior[0], " ".join(p[1] for p in partes), pior[2] or (cors[0] if cors else None))


def _driver_de(d):
    e = d["endereco"]
    ps = (d["power_state"] or "").lower()
    if ps in ("d3cold", "unknown"):
        return ("erro", "O SSD parou de responder. Desligue o computador, tire da tomada, espere 30 segundos "
                "e ligue de novo. (%s, power_state %s.)" % (e, d["power_state"]),
                "Corte total de energia: desligue, tire da tomada, segure o botão de ligar por 10 s, espere "
                "30 s. NÃO use remove/rescan.")
    drv = d["driver"]
    if drv == "vfio-pci":
        if not d["cdev"]:
            return ("erro", "O SSD foi preparado, mas este sistema não tem o acesso direto de que o "
                    "aplicativo precisa. (%s no vfio-pci, sem VFIO cdev.)" % e,
                    "Use um kernel 6.6+ com CONFIG_VFIO_DEVICE_CDEV=y.")
        if not d["cdev_existe"]:
            return ("erro", "A preparação do SSD ficou incompleta. Devolva o SSD ao uso normal e prepare de "
                    "novo. (%s no vfio-pci; %s não existe.)" % (e, d["cdev"]),
                    "No aplicativo, devolva o SSD ao uso normal e use o botão Preparar o SSD de novo.")
        return ("ok", "O SSD está preparado para a recuperação. (%s no vfio-pci, %s.)" % (e, d["cdev"]),
                "Não deixe o SSD ocioso: siga logo para a verificação, no aplicativo.")
    preparar = "Use o botão Preparar o SSD no aplicativo."
    if drv == "nvme":
        return ("info", "O SSD ainda está no uso normal do sistema: falta prepará-lo. (%s no driver nvme%s.)" %
                (e, ", %s" % d["nvme"] if d["nvme"] else ""), preparar)
    if d.get("travado"):
        return ("erro", "Não prepare este SSD: o firmware dele não fica pronto (veja o item SSD InnoGrit). "
                "(%s, sem driver.)" % e, "Corte a energia e verifique de novo.")
    if drv is None:
        return ("aviso", "O SSD ainda não foi preparado. Use o botão de preparar o SSD. (%s, sem driver.)" % e,
                preparar)
    return ("aviso", "O SSD está ligado a um driver inesperado: %s. (%s.)" % (drv, e),
            "Confira o dispositivo antes de continuar: lspci -k -s %s" % e)


def _i_driver(c):
    if not c["devs"]:
        return _item("driver", "info", "Nenhum SSD InnoGrit para conferir.")
    return _junta("driver", [_driver_de(d) for d in c["devs"]])


def _montagem_de(d):
    e = d["endereco"]
    montados = ["%s em %s" % (b["nome"], ", ".join(b["montagens"])) for b in d["blocos"] if b["montagens"]]
    if montados:
        return ("erro", "Este disco está EM USO pelo sistema: pode ser o disco do próprio sistema. "
                "(%s: %s.)" % (e, "; ".join(montados)),
                "NÃO use este disco. O SSD a recuperar não pode ser o do sistema; se for outro disco "
                "InnoGrit saudável, deixe-o fora (NETAC_DEV=<endereço do SSD certo>).")
    if d["blocos"] and not d["montagens_conferidas"]:
        return ("erro", "Não consegui conferir se o SSD está em uso pelo sistema. (%s; /proc/self/mountinfo "
                "não pôde ser lido.)" % e,
                "Confira à mão: lsblk -o NAME,SIZE,MOUNTPOINTS")
    if d["blocos"]:
        return ("ok", "O SSD não está em uso pelo sistema. (%s: %s, nada montado.)" %
                (e, ", ".join(b["nome"] for b in d["blocos"])), None)
    return ("ok", "O SSD não aparece como disco no sistema, então não está em uso. (%s.)" % e, None)


def _i_montagem(c):
    if not c["devs"]:
        return _item("montagem", "info", "Nenhum SSD InnoGrit para conferir.")
    return _junta("montagem", [_montagem_de(d) for d in c["devs"]])


def _i_firmware(c):
    cor = "Use o botão de baixar e conferir o firmware no aplicativo (ou escolha lá o arquivo .rar que você já tem)."
    pacote, fw_dir = c["pacote"], c["fw_dir"]
    try:
        with open(pacote, encoding="utf-8") as f:
            pk = json.load(f)
        pasta = os.path.join(fw_dir, pk["pasta"])
        partes = [(k, pk[k]["arquivo"], int(pk[k]["tamanho_bytes"]), pk[k]["sha256"])
                  for k in ("loader", "programmer", "rdisk")]
    except OSError:
        return _item("firmware", "erro", "Falta um arquivo do próprio aplicativo: a descrição do pacote de "
                     "firmware. (%s.)" % pacote,
                     "Reinstale o aplicativo. No repositório: restaure o arquivo (git checkout -- firmware/) "
                     "ou defina NETAC_PACOTE.")
    except (ValueError, KeyError, TypeError):
        return _item("firmware", "erro", "Um arquivo do próprio aplicativo está danificado: a descrição do "
                     "pacote de firmware. (%s.)" % pacote,
                     "Reinstale o aplicativo. No repositório: restaure o arquivo (git checkout -- firmware/).")
    faltando, errados, vazio = [], [], False
    for chave, nome, tam, sha in partes:
        try:
            with open(os.path.join(pasta, nome), "rb") as f:
                dados = f.read(tam + (1 << 20))  # nunca le muito mais que o esperado
        except OSError:
            faltando.append(chave)
            continue
        h = hashlib.sha256(dados).hexdigest()
        if len(dados) != tam or h != sha.lower():
            errados.append(chave)
            vazio = vazio or h == HASH_VAZIO
    if faltando or errados:
        det = []
        if faltando:
            det.append("Faltando: %s." % ", ".join(faltando))
        if errados:
            det.append("Conteúdo diferente do esperado: %s." % ", ".join(errados))
        if vazio:
            det.append("Há arquivo vazio: a extração falhou.")
        return _item("firmware", "erro", "Os arquivos de firmware não estão prontos para uso. Use o botão de "
                     "baixar o firmware. %s (Pasta: %s.)" % (" ".join(det), pasta),
                     "NÃO prossiga. " + cor + (" Se extrair à mão, use unrar, não 7z." if vazio else ""))
    return _item("firmware", "ok", "Os três arquivos de firmware estão presentes e conferem. (loader, "
                 "programmer e rdisk, sha256; pacote NAND %s.)" % pk.get("nand", "?"))


def _pin(raiz, usar_env):
    if usar_env and os.environ.get("NETAC_UPSTREAM_COMMIT"):
        return os.environ["NETAC_UPSTREAM_COMMIT"]
    txt = _le(os.path.join(raiz, "scripts/linux/_common.sh")) or ""
    m = re.search(r'^PIN="\$\{NETAC_UPSTREAM_COMMIT:-([0-9a-f]{40})\}"', txt, re.M) or \
        re.search(r'^PIN="?([0-9a-f]{40})"?', txt, re.M)
    return m.group(1) if m else PIN_PADRAO


def _git(args, onde):
    """(codigo, saida) do git em modo leitura; (None, motivo) se o git falta ou demora."""
    if not _which("git"):
        return None, "git não instalado"
    env = dict(os.environ, GIT_OPTIONAL_LOCKS="0", LC_ALL="C")  # sem atualizar o index do vendor/
    try:
        r = subprocess.run(["git", "-C", onde] + args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                           stderr=subprocess.DEVNULL, timeout=T_GIT, env=env)
        return r.returncode, r.stdout.decode("utf-8", "replace").strip()
    except subprocess.TimeoutExpired:
        return None, "git demorou demais"
    except OSError as e:
        return None, "git falhou (%s)" % e


def _head_sem_git(up):
    """Commit do HEAD lendo .git direto (HEAD solto ou ref simples). None se nao der."""
    head = _le(os.path.join(up, ".git/HEAD")) or ""
    if re.fullmatch(r"[0-9a-f]{40}", head):
        return head
    m = re.fullmatch(r"ref: (\S+)", head)
    alvo = _le(os.path.join(up, ".git", m.group(1))) if m else None
    return alvo if alvo and re.fullmatch(r"[0-9a-f]{40}", alvo) else None


def _i_upstream(c):
    up, pin = c["upstream"], c["pin"]
    baixar = "Use o botão Baixar o projeto de base no aplicativo."
    manifesto = os.path.join(os.path.dirname(up), "manifesto-upstream.json")
    if not os.path.isdir(os.path.join(up, ".git")) and os.path.isfile(manifesto):
        import caminhos  # instalado pelo pacote: o upstream vem junto, conferido arquivo a arquivo
        motivo = caminhos.confere_manifesto(up, manifesto)
        if motivo:
            return _item("upstream", "erro", "O projeto de base que vem no aplicativo não confere (%s)." % motivo,
                         "Reinstale o aplicativo.")
        return _item("upstream", "ok", "Vem no aplicativo, na versão revisada, sem alterações.")
    if not os.path.isdir(os.path.join(up, ".git")):
        return _item("upstream", "erro", "O projeto de base ainda não foi baixado. Use o botão de baixar o "
                     "projeto de base.", "%s (Pasta: %s.)" % (baixar, up))
    apagar = "Apague a pasta %s e use o botão Baixar o projeto de base no aplicativo." % up
    cod, head = _git(["rev-parse", "HEAD"], up)
    sem_git = cod is None
    if cod != 0:
        motivo = head if sem_git else "git rev-parse falhou"
        head = _head_sem_git(up)
        if not head:
            return _item("upstream", "erro", "Não consegui ler a versão do projeto de base. (%s; pasta %s.)" %
                         (motivo, up), apagar)
    if head != pin:
        return _item("upstream", "erro", "O projeto de base está numa versão diferente da revisada. (Commit %s, "
                     "não o revisado %s.)" % (head[:12], pin[:12]), apagar)
    if not os.path.isfile(os.path.join(up, "tools/recovery/netac_pipeline.py")):
        return _item("upstream", "erro", "O projeto de base está incompleto. (Falta netac_pipeline.py em "
                     "%s/tools/recovery.)" % up, apagar)
    cod, saida = (None, motivo) if sem_git else _git(["diff", "--quiet", "HEAD"], up)
    if cod == 0:
        return _item("upstream", "ok", "Na versão revisada, sem alterações. (Commit %s.)" % pin[:12])
    if cod == 1:
        return _item("upstream", "erro", "O projeto de base está na versão certa, mas os arquivos foram "
                     "ALTERADOS. (Commit %s.)" % pin[:12], apagar)
    return _item("upstream", "aviso", "O projeto de base está na versão certa, mas não consegui conferir se "
                 "há alterações. (Commit %s; %s.)" % (pin[:12], saida if cod is None else "git diff falhou"),
                 "Instale o git e confira: git -C %s status" % up)


def _i_secure_boot(c):
    try:
        with open(os.path.join(c["sysfs"], EFI_SECUREBOOT), "rb") as f:
            v = f.read(8)
        sb = "ligado" if len(v) >= 5 and v[4] == 1 else "desligado"
    except OSError:
        sb = "não informado"
    txt = _le(os.path.join(c["sysfs"], "kernel/security/lockdown"))
    m = re.search(r"\[(\w+)\]", txt or "")
    if not m:
        return _item("secure_boot", "info", "Secure Boot %s. O sistema não informou se há restrição de acesso "
                     "(lockdown do kernel)." % sb)
    if m.group(1) == "none":
        return _item("secure_boot", "ok", "Secure Boot %s; sem restrição de acesso do sistema (lockdown do "
                     "kernel desligado)." % sb)
    return _item("secure_boot", "aviso", "Secure Boot %s, com restrição de acesso do sistema. A recuperação "
                 "costuma funcionar assim mesmo. (Lockdown do kernel em modo %s.)" % (sb, m.group(1)),
                 "O VFIO costuma funcionar assim mesmo. Se abrir o dispositivo der 'Operation not "
                 "permitted', desligue o Secure Boot na BIOS e tente de novo.")


def _i_energia(c):
    base = os.path.join(c["sysfs"], "class/power_supply")
    baterias, tomada, fontes = [], False, 0
    for n in _lista(base):
        tipo = (_le(os.path.join(base, n, "type")) or "").lower()
        if tipo == "battery":
            if (_le(os.path.join(base, n, "scope")) or "").lower() == "device":
                continue  # bateria de mouse/teclado sem fio
            cap = _le(os.path.join(base, n, "capacity"))
            baterias.append("%s %s%%" % (n, cap) if cap else n)
            if (_le(os.path.join(base, n, "status")) or "").lower() in ("charging", "full"):
                tomada = True
        elif tipo in ("mains", "usb", "usb_c", "usb_pd", "wireless"):
            fontes += 1
            tomada = tomada or _le(os.path.join(base, n, "online")) == "1"
    aviso_geral = "Não deixe o computador suspender nem faltar energia durante a gravação."
    if not baterias:
        return _item("energia", "info", "Computador de mesa, sem bateria. " + aviso_geral)
    if tomada:
        return _item("energia", "ok", "Notebook ligado na tomada (bateria: %s)." % ", ".join(baterias))
    return _item("energia", "aviso", "O notebook está SÓ NA BATERIA (%s). Ligue o carregador antes de começar." %
                 ", ".join(baterias), "Ligue o carregador antes de começar. " + aviso_geral)


PROGRAMAS = [  # (programa, pacote, obrigatorio)
    ("git", "git", True), ("lspci", "pciutils", True), ("sudo", "sudo", True),
    ("lsblk", "util-linux", True), ("nvme", "nvme-cli", False), ("smartctl", "smartmontools", False),
    ("unrar", "unrar", False), ("parted", "parted", False), ("f3write", "f3", False),
    ("fio", "fio", False),
]


def _instalado():
    """Instalado pelo pacote: o projeto de base vem junto e o git nao e usado."""
    try:
        import caminhos
        return caminhos.INSTALADO
    except Exception:
        return False


def _programas():
    """PROGRAMAS com o git so obrigatorio quando o aplicativo roda do repositorio."""
    if not _instalado():
        return PROGRAMAS
    fora = {"git"}
    try:
        import caminhos
        if caminhos.fw_embutido_ok():
            fora.add("unrar")  # o firmware ja vem no pacote: nada para extrair
    except Exception:
        pass
    return [x for x in PROGRAMAS if x[0] not in fora]


def _i_programas(c):
    progs = _programas()
    falta_obr = [p for p, _, obr in progs if obr and not _which(p)]
    falta_opc = [p for p, _, obr in progs if not obr and not _which(p)]
    cor = "Use o botão Instalar os programas no aplicativo."
    botao = " Use o botão de instalar os programas."
    if falta_obr:
        return _item("programas", "erro", "Faltam programas de que a recuperação precisa: %s.%s%s" % (
            ", ".join(falta_obr), " Também faltam: %s." % ", ".join(falta_opc) if falta_opc else "", botao), cor)
    if falta_opc:
        return _item("programas", "aviso", "Faltam programas usados na extração do firmware e nos testes "
                     "finais: %s.%s" % (", ".join(falta_opc), botao), cor)
    return _item("programas", "ok", "Todos instalados (%s)." % ", ".join(p for p, _, _ in progs))


def _i_python(c):
    v = sys.version_info
    txt = "Python %d.%d.%d." % (v[0], v[1], v[2])
    if v >= (3, 8):
        return _item("python", "ok", txt)
    return _item("python", "erro", txt + " O aplicativo precisa do 3.8 ou mais novo.", "Atualize o Python.")


def _gi_versoes():
    """{"Gtk": [...], "Adw": [...]} com as versoes instaladas, ou None se nao ha PyGObject.
    Nao chama gi.require_version: so pergunta ao repositorio, sem fixar versao no processo."""
    try:
        import gi
    except Exception:
        return None
    try:
        rep = gi.Repository.get_default()
        return {n: list(rep.enumerate_versions(n)) for n in ("Gtk", "Adw")}
    except Exception:
        vers = {"Gtk": [], "Adw": []}
        for pasta in ("/usr/lib/*/girepository-1.0", "/usr/lib64/girepository-1.0", "/usr/lib/girepository-1.0"):
            for arq in glob.glob(pasta + "/*.typelib"):
                m = re.fullmatch(r"(Gtk|Adw)-(.+)\.typelib", os.path.basename(arq))
                if m:
                    vers[m.group(1)].append(m.group(2))
        return vers


def _i_interface(c):
    cor = ("No terminal: sudo apt install python3-gi gir1.2-gtk-4.0 gir1.2-adw-1   (com a janela aberta, use o "
           "botão Instalar os programas)")
    v = _gi_versoes()
    if v is None:
        return _item("interface", "aviso", "Falta um componente de que a janela do aplicativo precisa para "
                     "abrir (PyGObject, pacote python3-gi).", cor)
    falta = [n for n, ok in (("GTK 4", "4.0" in v.get("Gtk", [])), ("libadwaita 1", "1" in v.get("Adw", []))) if not ok]
    if falta:
        return _item("interface", "aviso", "Falta um componente de que a janela do aplicativo precisa para "
                     "abrir: %s. (O PyGObject está presente.)" % " e ".join(falta), cor)
    return _item("interface", "ok", "Os componentes da janela estão presentes (PyGObject, GTK 4 e libadwaita 1).")


_FUNCOES = {
    "kernel": _i_kernel, "iommu": _i_iommu, "vfio_cdev": _i_vfio_cdev, "iommufd": _i_iommufd,
    "dispositivo": _i_dispositivo, "driver": _i_driver, "montagem": _i_montagem, "firmware": _i_firmware,
    "upstream": _i_upstream, "secure_boot": _i_secure_boot, "energia": _i_energia,
    "programas": _i_programas, "python": _i_python, "interface": _i_interface,
}


def rodar(raiz=None, sysfs="/sys", dev="/dev", proc="/proc", boot="/boot"):
    """Roda todos os itens, na ordem de ITENS. Cada item:
      {"id", "titulo", "estado": "ok"|"aviso"|"erro"|"info", "detalhe", "correcao": str ou None}
    raiz=None usa este repositorio e respeita NETAC_FW_DIR, NETAC_PACOTE, NETAC_UPSTREAM e
    NETAC_UPSTREAM_COMMIT, como os scripts. Com raiz informada, so os caminhos dentro dela valem."""
    usar_env = raiz is None
    raiz = ROOT if raiz is None else raiz
    amb = os.environ.get if usar_env else (lambda nome, padrao=None: padrao)
    saida = []
    try:
        if usar_env:  # do repositorio ou instalado: o firmware do aplicativo, se veio; senao o da pessoa
            import caminhos
            fw_dir = amb("NETAC_FW_DIR") or caminhos.fw_disponivel()
            pacote = amb("NETAC_PACOTE") or caminhos.PACOTE
        else:
            fw_dir = os.path.join(raiz, "firmware")
            pacote = os.path.join(fw_dir, "pacote-3SJ11.json")
        c = {
            "raiz": raiz, "sysfs": sysfs, "dev": dev, "proc": proc, "boot": boot,
            "fw_dir": fw_dir,
            "pacote": pacote,
            "upstream": amb("NETAC_UPSTREAM") or os.path.join(raiz, "vendor", "netac-nv7000-recovery"),
            "pin": _pin(raiz, usar_env),
            "config": _config_kernel(boot, proc),
            "devs": dispositivos(sysfs, dev, proc),
        }
    except Exception as e:
        c, falha = None, e
    for id_, _ in ITENS:
        try:
            if c is None:
                raise falha
            it = _FUNCOES[id_](c)
        except Exception as e:  # um item quebrado nao derruba os outros
            it = _item(id_, "erro", "Falha interna ao conferir este item (%s: %s)." % (type(e).__name__, e),
                       "Verifique de novo. Se a falha continuar, relate este erro.")
        saida.append(it)
    return saida


def resumo(itens):
    """Uma frase: pronto para recuperar, ou o que falta."""
    try:
        erros = [i["titulo"] for i in itens if i.get("estado") == "erro"]
        avisos = [i["titulo"] for i in itens if i.get("estado") == "aviso"]
    except Exception:
        return "Não consegui resumir o diagnóstico."
    if erros:
        return "Ainda não dá para recuperar. Falta resolver: %s." % "; ".join(erros)
    if avisos:
        return "Pronto para recuperar, com %d aviso%s para conferir antes: %s." % (
            len(avisos), "" if len(avisos) == 1 else "s", "; ".join(avisos))
    return "Pronto para recuperar."


# ---------------------------------------------------------------- terminal
_MARCA = {"ok": ("[ ok ]", "1;32"), "aviso": ("[aviso]", "1;33"), "erro": ("[erro]", "1;31"),
          "info": ("[info]", "1;34")}


def relatorio(itens, devs, cor=False):
    """Texto do relatorio (o que `python3 tools/diagnostico.py` imprime)."""
    linhas = ["Diagnóstico (somente leitura) - recuperação de SSD InnoGrit IG5236", ""]
    for i in itens:
        marca, c = _MARCA.get(i["estado"], ("[ ?? ]", "0"))
        if cor:
            marca = "\033[%sm%s\033[0m" % (c, marca)
        linhas.append("%s %s" % (marca, i["titulo"]))
        linhas.append("        %s" % i["detalhe"])
        if i["correcao"]:
            linhas.append("        -> %s" % i["correcao"])
    linhas.append("")
    for d in devs:
        linhas.append("Dispositivo %s [%s]%s | driver: %s | porta: %s | power_state: %s" % (
            d["endereco"], d["id"], " ROM mode" if d["rom_mode"] else "", d["driver"] or "nenhum",
            d["porta"] or "?", d["power_state"] or "?"))
        if d["nvme"]:
            linhas.append("    %s: modelo %s, FW %s" % (d["nvme"], d["modelo"] or "?", d["firmware_rev"] or "?"))
        for b in d["blocos"]:
            tam = "%.2f GB" % (b["tamanho_bytes"] / 1e9) if b["tamanho_bytes"] is not None else "?"
            linhas.append("    %s (%s)%s" % (b["nome"], tam,
                          " MONTADO em " + ", ".join(b["montagens"]) if b["montagens"] else ""))
        if d["cdev"]:
            linhas.append("    cdev: %s%s" % (d["cdev"], "" if d["cdev_existe"] else " (NÃO existe)"))
    if devs:
        linhas.append("")
    linhas.append("Resumo: " + resumo(itens))
    return "\n".join(linhas)


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if any(a in ("-h", "--help") for a in argv):
        print(__doc__)
        return 0
    itens, devs = rodar(), dispositivos()
    if "--json" in argv:
        print(json.dumps({"resumo": resumo(itens), "itens": itens, "dispositivos": devs},
                         indent=2, ensure_ascii=False))
    else:
        print(relatorio(itens, devs, cor=sys.stdout.isatty()))
    return 1 if any(i["estado"] == "erro" for i in itens) else 0


if __name__ == "__main__":
    sys.exit(main())

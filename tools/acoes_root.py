#!/usr/bin/env python3
"""Acoes que precisam de root, chamadas pela janela via pkexec (a senha e pedida pelo proprio
sistema). So existem as acoes abaixo; nada de comando livre, caminho ou ambiente vindos de quem chama.

  pkexec /usr/bin/python3 -B -I tools/acoes_root.py ACAO ...
    dependencias [--multiverse]          instala os programas necessarios (apt)
    iommufd                              carrega o modulo que cria /dev/iommu
    preparar --dev 0000:BB:DD.F [--aceitar-id]   liga o SSD ao vfio-pci
    desfazer --dev 0000:BB:DD.F          devolve o SSD (so se estiver no vfio-pci) ao nvme
    executor --modo check|run --dev ... --uid UID   lanca o executor (unidade systemd)
    smart --dev ...                      SMART do SSD (so leitura)
    apst                                 desliga o APST no GRUB (com backup)
    f3 --dev ... --modo rapido|completo --confirmar NOME --uid UID   APAGA o SSD e testa com F3
  python3 tools/acoes_root.py estado     (nao precisa de root)

Saida: linhas de andamento no stdout e, por ultimo, UMA linha JSON {"ok": bool, "mensagem": str, ...}.
Codigo de saida 0 quando ok, 1 quando recusado ou falhou.

Instalado pelo pacote (/usr/lib/ig5236), todo o codigo que roda aqui e do root. Rodando do
repositorio (desenvolvimento), o codigo pertence ao usuario comum: quem controla essa conta controla
o que roda como root (o mesmo risco de 'sudo ./script'). Em qualquer caso, registros e a copia do
firmware usada na gravacao ficam em pastas do root (/var/log/ig5236, /var/lib/ig5236)."""
import argparse, errno, fcntl, glob, json, os, re, shutil, stat, subprocess, sys, tempfile, time

RAIZ = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
sys.path.insert(0, os.path.join(RAIZ, "tools"))
import caminhos
UNIDADE, UNIDADE_F3 = "ig5236-executor", "ig5236-f3"
PASTA_SOCKET = "/run/ig5236"
LOGS = caminhos.LOGS_ROOT  # pasta do root: nada do que o usuario controla e aberto para escrita
VENDOR, ID_ROM = 0x1DBE, 0x5636
RE_DEV = re.compile(r"[0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-7]")
PIN_PADRAO = "7b2f464871f6c2443691114046c7689e5bba4e4d"
PACOTES = ["git", "python3", "python3-gi", "gir1.2-gtk-4.0", "gir1.2-adw-1", "pciutils", "nvme-cli",
           "smartmontools", "f3", "parted", "e2fsprogs"]
APST = "nvme_core.default_ps_max_latency_us=0"
# Seguranca contra desligar/suspender no meio da gravacao (o processo que segura o SSD nao pode morrer)
INIBE = ["systemd-inhibit", "--what=shutdown:sleep:idle:handle-power-key:handle-suspend-key:"
         "handle-hibernate-key:handle-lid-switch", "--who=Recuperacao IG5236",
         "--why=Gravando firmware no SSD: nao desligue", "--mode=block"]
PROTEGE = ["--property=TimeoutStopSec=infinity", "--property=SendSIGKILL=no",
           "--property=OOMScoreAdjust=-1000", "--property=KillSignal=SIGCONT"]


class Recusa(Exception):
    """A acao foi recusada (motivo para a pessoa); nada perigoso foi feito."""


def comando(args, timeout=30, vivo=False):
    """Roda um programa sem shell e devolve (codigo, saida). vivo: repassa cada linha na hora."""
    try:
        if not vivo:
            r = subprocess.run(args, capture_output=True, text=True, errors="replace", timeout=timeout,
                               stdin=subprocess.DEVNULL)
            return r.returncode, (r.stdout + r.stderr).strip()
        p = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                             errors="replace", stdin=subprocess.DEVNULL)
        linhas, fim = [], time.monotonic() + timeout
        for linha in p.stdout:
            linhas.append(linha.rstrip())
            print("  " + linha.rstrip(), flush=True)
            if time.monotonic() > fim:
                p.kill()
        return p.wait(), "\n".join(linhas[-60:])
    except (OSError, subprocess.TimeoutExpired) as e:
        return 127, str(e)


def escreve(caminho, valor):
    with open(caminho, "w") as f:
        f.write(valor)


def le(caminho):
    try:
        with open(caminho) as f:
            return f.read().strip()
    except OSError:
        return None


def pasta_nossa(pasta, modo=0o755):
    """Cria (ou confere) uma pasta que so quem roda esta acao controla: nada de symlink no caminho
    final nem pasta de outro dono."""
    os.makedirs(pasta, mode=modo, exist_ok=True)
    st = os.lstat(pasta)
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.geteuid() or st.st_mode & 0o022:
        raise Recusa(f"A pasta {pasta} não é segura (dono ou permissões inesperados). Nada foi feito.")
    return pasta


def abre_log(pasta, prefixo, uid):
    """Log novo: sem seguir symlink, sem reaproveitar arquivo, legivel pela pessoa."""
    pasta_nossa(pasta)
    base = os.path.join(pasta, time.strftime(f"{prefixo}-%Y%m%d-%H%M%S"))
    for n in range(100):
        nome = base + (f"-{n}" if n else "") + ".log"
        try:
            fd = os.open(nome, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o644)
        except FileExistsError:
            continue
        return nome, fd
    raise Recusa("Não consegui criar o arquivo de registro.")


class Acoes:
    """sysfs, dev, proc, pasta, grub e o executor de programas sao injetaveis so para os testes
    (nunca pela linha de comando: como root, isso permitiria escrever em qualquer caminho)."""

    def __init__(self, sysfs="/sys", dev="/dev", proc="/proc", rodar=comando, dormir=time.sleep,
                 pasta=PASTA_SOCKET, grub="/etc/default/grub", logs=LOGS, fw_root=caminhos.FW_ROOT):
        self.sysfs, self.dev, self.proc, self.rodar, self.dormir = sysfs, dev, proc, rodar, dormir
        self.pasta, self.grub, self.logs, self.fw_root = pasta, grub, logs, fw_root

    def pci(self, end, *partes):
        return os.path.join(self.sysfs, "bus/pci/devices", end, *partes)

    # ---- conferencias ----
    def unidade_ativa(self, unidade):
        """Falha fechado: so 'inactive'/'failed'/'unknown' contam como parada."""
        cod, saida = self.rodar(["systemctl", "is-active", unidade], 10)
        ultima = saida.splitlines()[-1].strip() if saida else ""
        return ultima not in ("inactive", "failed", "unknown")

    def executor_ativo(self):
        if self.unidade_ativa(UNIDADE):
            return True
        try:  # um executor lancado fora do systemd tambem segura a trava
            fd = os.open(os.path.join(self.pasta, "executor.lock"), os.O_RDONLY | os.O_NOFOLLOW)
        except FileNotFoundError:
            return False
        except OSError:
            return True
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return False
        except BlockingIOError:
            return True
        finally:
            os.close(fd)

    def driver(self, end):
        p = self.pci(end, "driver")
        return os.path.basename(os.path.realpath(p)) if os.path.exists(p) else None

    def confere_dev(self, end, aceitar_id=False):
        if not RE_DEV.fullmatch(end or ""):
            raise Recusa(f"Endereço PCI inválido: {end!r}.")
        if not os.path.isdir(self.pci(end)):
            raise Recusa(f"O dispositivo {end} não existe (o SSD saiu do barramento?).")
        try:
            vendor, did = int(le(self.pci(end, "vendor")), 16), int(le(self.pci(end, "device")), 16)
        except (TypeError, ValueError):
            raise Recusa(f"Não consegui ler o ID de {end}.")
        if vendor != VENDOR:
            raise Recusa(f"{end} não é um dispositivo InnoGrit. Nada foi feito.")
        if did != ID_ROM and not aceitar_id:
            raise Recusa(f"O ID é 1dbe:{did:04x}, não 1dbe:5636 (ROM mode). Se for 1dbe:5236, o disco "
                         "provavelmente já tem firmware completo. Confirme na janela para continuar.")
        return did

    def blocos(self, end):
        """Nomes dos discos (nvme0n1...) deste SSD, quando ele esta no driver nvme."""
        return sorted(os.path.basename(p) for p in glob.glob(self.pci(end, "nvme", "nvme*", "nvme*n*"))
                      if re.fullmatch(r"nvme\d+n\d+", os.path.basename(p)))

    def exclusivo(self, nome):
        """Abre o disco com O_EXCL: o kernel recusa (EBUSY) se houver QUALQUER uso (montagem em outro
        namespace, LVM, RAID, swap, btrfs, ZFS...). E a conferencia logo antes de mexer."""
        if glob.glob(os.path.join(self.sysfs, "block", nome, "holders", "*")):
            raise Recusa(f"O disco {nome} está em uso por outro dispositivo (LVM, RAID ou criptografia). Nada foi feito.")
        try:
            fd = os.open(os.path.join(self.dev, nome), os.O_RDONLY | os.O_EXCL)
        except OSError as e:
            if e.errno == errno.EBUSY:
                raise Recusa(f"O disco {nome} está em uso pelo sistema. Nada foi feito.")
            raise Recusa(f"Não consegui abrir {nome}: {e.strerror}.")
        os.close(fd)

    def confere_nao_montado(self, end):
        import diagnostico
        d = next((x for x in diagnostico.dispositivos(self.sysfs, self.dev, self.proc) if x["endereco"] == end), None)
        if d is None:
            raise Recusa(f"{end} não aparece na lista de dispositivos InnoGrit.")
        if not d["montagens_conferidas"]:
            raise Recusa("Não consegui ler os pontos de montagem. Por segurança, nada foi feito.")
        if d["montado"]:
            raise Recusa(f"O SSD {end} tem partições MONTADAS (disco do sistema ou em uso). Nada foi feito.")
        return d

    def cdev(self, end):
        try:
            vfs = sorted(os.listdir(self.pci(end, "vfio-dev")))
        except OSError:
            vfs = []
        if not vfs:
            raise Recusa(f"{end} não está ligado ao vfio-pci. Use \"Ligar ao VFIO\" na Preparação.")
        cdev = os.path.join(self.dev, "vfio/devices", vfs[0])
        if not os.path.exists(cdev):
            raise Recusa(f"{cdev} não existe.")
        return cdev

    def confere_upstream(self, up=caminhos.UPSTREAM):
        """Instalado: confere cada arquivo contra o manifesto do pacote. Do repositorio: git (contra
        acidente, nao contra atacante)."""
        if not os.path.isdir(os.path.join(up, ".git")):
            motivo = caminhos.confere_manifesto(up, os.path.join(os.path.dirname(up), "manifesto-upstream.json"))
            if motivo:
                raise Recusa(f"O projeto upstream do aplicativo não confere ({motivo}). Reinstale o aplicativo.")
            return
        texto = le(os.path.join(RAIZ, "scripts", "linux", "_common.sh")) or ""
        m = re.search(r'NETAC_UPSTREAM_COMMIT:-([0-9a-f]{40})', texto)
        pin = m.group(1) if m else PIN_PADRAO
        git = ["git", "-c", f"safe.directory={up}", "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null",
               "-C", up]
        cod, head = self.rodar(git + ["rev-parse", "HEAD"], 15)
        if cod != 0 or head.strip() != pin:
            raise Recusa("O projeto upstream não está na versão revisada. Use \"Baixar o projeto upstream\" "
                         "na Preparação (apague a pasta vendor/netac-nv7000-recovery antes).")
        cod, sobra = self.rodar(git + ["status", "--porcelain", "--ignored", "--untracked-files=all"], 15)
        estranhos = [l for l in sobra.splitlines() if l.strip() and "__pycache__/" not in l]
        if cod != 0 or estranhos:
            raise Recusa("Arquivos do projeto upstream foram alterados ou acrescentados. Apague a pasta "
                         "vendor/netac-nv7000-recovery e baixe de novo na Preparação.")

    def prepara_firmware(self, uid):
        """Copia o firmware conferido (o do aplicativo, se veio; senao o da pessoa) para a pasta do
        root usada na gravacao. A conferencia e feita nos bytes lidos, e so eles sao gravados."""
        pk = caminhos.pacote()
        fontes = [caminhos.FW_EMBUTIDO] + ([caminhos.fw_usuario(uid)] if caminhos.INSTALADO else [])
        for fonte in fontes:
            dados, _ = caminhos.le_fw(fonte, pk)
            if dados:
                break
        else:
            raise Recusa("O firmware não está pronto. Use \"Obter o firmware\" na Preparação.")
        pasta_nossa(os.path.dirname(self.fw_root))
        if os.path.lexists(self.fw_root):
            shutil.rmtree(self.fw_root) if not os.path.islink(self.fw_root) else os.unlink(self.fw_root)
        destino = os.path.join(pasta_nossa(self.fw_root), pk["pasta"])
        pasta_nossa(destino)
        for c, b in dados.items():
            fd = os.open(os.path.join(destino, pk[c]["arquivo"]), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o444)
            with os.fdopen(fd, "wb") as f:
                f.write(b)
        return self.fw_root

    # ---- acoes ----
    def dependencias(self, multiverse=False):
        apt = ["env", "DEBIAN_FRONTEND=noninteractive", "apt-get", "-y", "-o", "DPkg::Lock::Timeout=300"]
        if multiverse:
            print("Habilitando o repositório multiverse do Ubuntu (onde fica o unrar)...", flush=True)
            cod, saida = self.rodar(["add-apt-repository", "-y", "multiverse"], 600, vivo=True)
            if cod != 0:
                raise Recusa("Não consegui habilitar o repositório multiverse.")
        print("Atualizando a lista de pacotes...", flush=True)
        cod, _ = self.rodar(apt + ["update"], 900, vivo=True)
        if cod != 0:
            raise Recusa("Não consegui atualizar a lista de pacotes. Confira a internet e tente de novo.")
        print("Instalando: " + " ".join(PACOTES), flush=True)
        cod, _ = self.rodar(apt + ["install"] + PACOTES, 1800, vivo=True)
        if cod != 0:
            raise Recusa("A instalação falhou. Confira a internet e tente de novo.")
        cod, _ = self.rodar(apt + ["install", "unrar"], 900, vivo=True)
        if cod != 0:
            return {"mensagem": "Programas instalados, menos o unrar (ele fica no repositório multiverse).",
                    "falta_unrar": True}
        return {"mensagem": "Todos os programas necessários estão instalados.", "falta_unrar": False}

    def iommufd(self):
        self.rodar(["modprobe", "iommufd"], 30)
        if not os.path.exists(os.path.join(self.dev, "iommu")):
            raise Recusa("/dev/iommu continua ausente: este kernel não tem o iommufd.")
        return {"mensagem": "/dev/iommu presente."}

    def preparar(self, end, aceitar_id=False):
        if self.executor_ativo():
            raise Recusa("O executor está rodando: não mexo no SSD agora.")
        self.confere_dev(end, aceitar_id)
        d = self.confere_nao_montado(end)
        drv = d["driver"]
        if drv == "nvme":
            for nome in self.blocos(end):
                self.exclusivo(nome)
        print(f"Dispositivo {end} ({d['id']}), driver atual: {drv}, porta: {d['porta']}", flush=True)
        cod, saida = self.rodar(["modprobe", "vfio-pci"], 30)
        if cod != 0:
            raise Recusa(f"Não consegui carregar o vfio-pci: {saida}")
        self.iommufd()
        p = os.path.join(self.sysfs, "module/vfio_pci/parameters/disable_idle_d3")
        if os.path.exists(p):
            escreve(p, "Y")
        for alvo in filter(None, (d["porta"], end)):
            for arq, valor in (("d3cold_allowed", "0"), ("power/control", "on")):
                try:
                    escreve(self.pci(alvo, arq), valor)
                except OSError:
                    pass
        if drv and drv != "vfio-pci":
            print(f"Soltando {end} do driver {drv}.", flush=True)
            escreve(os.path.join(self.sysfs, "bus/pci/drivers", drv, "unbind"), end)
        escreve(self.pci(end, "driver_override"), "vfio-pci")
        if drv != "vfio-pci":
            try:
                escreve(os.path.join(self.sysfs, "bus/pci/drivers/vfio-pci/bind"), end)
            except OSError as e:
                raise Recusa(f"A ligação ao vfio-pci falhou: {e}")
        self.dormir(1)
        cdev = self.cdev(end)
        estado = le(self.pci(end, "power_state"))
        return {"mensagem": f"Ligado ao vfio-pci ({estado}). O SSD não aparece como disco até ser devolvido.",
                "cdev": cdev}

    def desfazer(self, end):
        if self.executor_ativo():
            raise Recusa("O executor está rodando: não mexo no SSD agora.")
        self.confere_dev(end, aceitar_id=True)
        drv = self.driver(end)
        if drv not in (None, "vfio-pci"):
            raise Recusa(f"O SSD já está no driver {drv}: não há o que devolver. Nada foi feito.")
        if drv:
            escreve(os.path.join(self.sysfs, "bus/pci/drivers/vfio-pci/unbind"), end)
        escreve(self.pci(end, "driver_override"), "\n")
        self.rodar(["modprobe", "nvme"], 30)
        escreve(os.path.join(self.sysfs, "bus/pci/drivers_probe"), end)
        self.dormir(2)
        novo = self.driver(end)
        return {"mensagem": f"Driver agora: {novo or 'nenhum'}.", "driver": novo}

    def executor(self, modo, end, uid):
        if modo not in ("check", "run"):
            raise Recusa("modo inválido")
        quem = os.environ.get("PKEXEC_UID")
        if quem is not None and quem.isdigit() and int(quem) != uid:
            raise Recusa("O usuário pedido não é o de quem digitou a senha.")
        if self.executor_ativo():
            raise Recusa("Já existe um executor rodando. Abra a Recuperação para se conectar a ele.")
        if self.unidade_ativa(UNIDADE_F3):
            raise Recusa("O teste F3 está rodando.")
        self.confere_dev(end, aceitar_id=True)
        cdev = self.cdev(end)
        self.confere_upstream()
        fw = self.prepara_firmware(uid)
        pasta_nossa(self.logs)
        cmd = (["systemd-run", f"--unit={UNIDADE}", "--collect", "--quiet", "--property=Type=exec"] + PROTEGE +
               [f"--working-directory={RAIZ}", f"--setenv=NETAC_CDEV={cdev}", "--setenv=NETAC_QSIZE=2",
                f"--setenv=NETAC_FW_DIR={fw}", f"--setenv=NETAC_PACOTE={caminhos.PACOTE}"] + INIBE +
               [sys.executable, "-B", "-I", os.path.join(RAIZ, "tools", "executor.py"),
                "--modo", modo, "--dev", end, "--uid", str(uid), "--pasta", self.pasta, "--logs", self.logs])
        cod, saida = self.rodar(cmd, 30)
        if cod != 0:
            raise Recusa(f"Não consegui iniciar o executor (systemd-run falhou): {saida}")
        sock = os.path.join(self.pasta, "executor.sock")
        for _ in range(50):  # so diz ok quando o socket existir
            if os.path.exists(sock):
                break
            self.dormir(0.2)
        else:
            raise Recusa("O executor foi iniciado mas não abriu a conexão. Veja os Registros.")
        return {"mensagem": f"Executor ({modo}) iniciado.", "socket": sock}

    def smart(self, end):
        self.confere_dev(end, aceitar_id=True)
        ctrls = sorted(os.path.basename(p) for p in glob.glob(self.pci(end, "nvme", "nvme*"))
                       if re.fullmatch(r"nvme\d+", os.path.basename(p)))
        if self.driver(end) != "nvme" or not ctrls:
            raise Recusa("O SSD não está no driver nvme. Devolva-o ao nvme (ou corte a energia) primeiro.")
        cod, texto = self.rodar(["smartctl", "-a", os.path.join(self.dev, ctrls[0])], 60)
        if cod & 0b11:  # bits 0-1: erro de linha de comando ou de abertura
            raise Recusa("Não consegui ler o SMART do SSD.")
        return {"mensagem": "SMART lido.", "texto": texto}

    def apst(self):
        texto = le(self.grub)
        if texto is None:
            raise Recusa("Este sistema não usa GRUB no lugar padrão: não consigo desligar o APST por aqui.")
        if APST in texto:
            return {"mensagem": "O APST já está desligado no GRUB.", "mudou": False}
        novo, n = re.subn(r'^(GRUB_CMDLINE_LINUX_DEFAULT=")([^"]*)"', lambda m: m[1] + (m[2] + " " + APST).strip() + '"',
                          texto, count=1, flags=re.M)
        if n != 1:
            raise Recusa("O arquivo do GRUB tem um formato que eu não reconheço. Nada foi alterado.")
        backup = f"{self.grub}.bak.{time.strftime('%Y%m%d%H%M%S')}"
        shutil.copy2(self.grub, backup)
        tmp = self.grub + ".ig5236-novo"
        escreve(tmp, novo + "\n")
        os.chmod(tmp, os.stat(self.grub).st_mode & 0o777)
        os.replace(tmp, self.grub)
        cod, saida = self.rodar(["update-grub"], 300, vivo=True)
        if cod != 0:
            shutil.copy2(backup, self.grub)
            raise Recusa("update-grub falhou; o arquivo original foi restaurado.")
        return {"mensagem": "APST desligado. Vale a partir da próxima reinicialização.", "mudou": True,
                "backup": backup}

    def f3(self, end, modo, confirmar, uid):
        if modo not in ("rapido", "completo"):
            raise Recusa("modo inválido")
        quem = os.environ.get("PKEXEC_UID")
        if quem is not None and quem.isdigit() and int(quem) != uid:
            raise Recusa("O usuário pedido não é o de quem digitou a senha.")
        if self.executor_ativo() or self.unidade_ativa(UNIDADE_F3):
            raise Recusa("Já tem uma tarefa rodando com o SSD. Espere ela terminar.")
        bloco = self.confere_f3(end, confirmar)
        if self.rodar is comando and not shutil.which("f3write"):
            raise Recusa("Falta o programa f3. Use \"Instalar dependências\".")
        nome_log, fd = abre_log(self.logs, "f3", uid)
        os.close(fd)
        cmd = (["systemd-run", f"--unit={UNIDADE_F3}", "--collect", "--quiet", "--property=Type=exec",
                f"--working-directory={RAIZ}"] +
               [sys.executable, "-B", "-I", os.path.realpath(__file__), "f3-trabalho", "--dev", end,
                "--modo", modo, "--confirmar", bloco, "--log", nome_log])
        cod, saida = self.rodar(cmd, 30)
        if cod != 0:
            raise Recusa(f"Não consegui iniciar o teste: {saida}")
        return {"mensagem": f"Teste F3 ({modo}) iniciado em {bloco}.", "log": nome_log}

    def confere_f3(self, end, confirmar):
        self.confere_dev(end, aceitar_id=True)
        if self.driver(end) != "nvme":
            raise Recusa("O SSD precisa estar no driver nvme (recuperado e com a energia cortada).")
        nomes = self.blocos(end)
        if len(nomes) != 1:
            raise Recusa("Não achei exatamente um disco neste SSD.")
        if confirmar != nomes[0]:
            raise Recusa(f"O nome digitado não é o do disco ({nomes[0]}). Nada foi apagado.")
        self.confere_nao_montado(end)
        self.exclusivo(nomes[0])
        return nomes[0]

    def f3_trabalho(self, end, modo, confirmar, log):
        """Roda dentro da unidade systemd: apaga, formata, testa e desmonta. Tudo vai para o log."""
        if not (os.path.dirname(os.path.realpath(log)) == os.path.realpath(self.logs) and
                os.path.basename(log).startswith("f3-") and not os.path.islink(log)):
            raise Recusa("Arquivo de registro inválido.")
        fd = os.open(log, os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW)
        os.dup2(fd, 1)
        os.dup2(fd, 2)
        os.close(fd)
        sys.stdout = os.fdopen(1, "w", buffering=1)
        bloco = self.confere_f3(end, confirmar)
        disco = os.path.join(self.dev, bloco)
        part = disco + "p1"
        print(f"ETAPA apagando: criando tabela GPT e uma partição de teste em {bloco}", flush=True)
        for args in (["parted", "-s", disco, "mklabel", "gpt", "mkpart", "teste-f3", "ext4", "1MiB", "100%"],
                     ["partprobe", disco], ["udevadm", "settle"]):
            cod, saida = self.rodar(args, 120, vivo=True)
            if cod != 0 and args[0] != "partprobe":
                raise Recusa(f"{args[0]} falhou.")
        self.dormir(1)
        if not os.path.exists(part):
            raise Recusa("A partição de teste não apareceu.")
        print("ETAPA formatando", flush=True)
        cod, _ = self.rodar(["mkfs.ext4", "-F", "-L", "teste-f3", part], 600, vivo=True)
        if cod != 0:
            raise Recusa("A formatação falhou.")
        ponto = tempfile.mkdtemp(prefix="ig5236-f3-", dir="/run")
        cod, _ = self.rodar(["mount", "-o", "nosuid,nodev,noexec", part, ponto], 60)
        if cod != 0:
            os.rmdir(ponto)
            raise Recusa("Não consegui montar a partição de teste.")
        try:
            fonte = self.rodar(["findmnt", "-n", "-o", "SOURCE", ponto], 10)[1].strip()
            if fonte != part:
                raise Recusa("A partição montada não é a do SSD. Teste cancelado para não encher outro disco.")
            limite = ["--end-at=100"] if modo == "rapido" else []
            print("ETAPA escrevendo (f3write)", flush=True)
            cod, _ = self.rodar(["f3write"] + limite + [ponto], 7 * 24 * 3600, vivo=True)
            print("ETAPA lendo (f3read)", flush=True)
            cod, saida = self.rodar(["f3read", ponto], 7 * 24 * 3600, vivo=True)
        finally:
            for h2w in glob.glob(os.path.join(ponto, "*.h2w")):
                os.unlink(h2w)
            self.rodar(["umount", ponto], 120)
            try:
                os.rmdir(ponto)
            except OSError:
                pass
        perdido = re.search(r"Data LOST:\s*([^\n]+)", saida)
        bom = bool(perdido) and re.match(r"0\.00 Byte", perdido.group(1).strip()) is not None
        print(f"RESULTADO {'APROVADO' if bom else 'REPROVADO'}: Data LOST: {perdido.group(1).strip() if perdido else '?'}",
              flush=True)
        return {"mensagem": "Teste F3 aprovado: nenhum dado perdido." if bom else "Teste F3 encontrou perda de dados.",
                "aprovado": bom}

    def estado(self):
        ativo, f3 = self.executor_ativo(), self.unidade_ativa(UNIDADE_F3)
        logs = sorted(glob.glob(os.path.join(self.logs, "f3-*.log")), key=os.path.getmtime)
        return {"mensagem": "executor rodando" if ativo else "nenhum executor rodando",
                "executor_ativo": ativo, "socket": os.path.join(self.pasta, "executor.sock"),
                "f3_ativo": f3, "f3_log": logs[-1] if logs else None}


def main(argv=None, acoes=None):
    a = argparse.ArgumentParser(description="Ações com root da recuperação IG5236 (usadas pela janela).")
    sub = a.add_subparsers(dest="acao", required=True)
    sub.add_parser("iommufd")
    sub.add_parser("estado")
    sub.add_parser("apst")
    sub.add_parser("dependencias").add_argument("--multiverse", action="store_true")
    for nome in ("preparar", "desfazer", "smart"):
        s = sub.add_parser(nome)
        s.add_argument("--dev", required=True)
        if nome == "preparar":
            s.add_argument("--aceitar-id", action="store_true")
    s = sub.add_parser("executor")
    s.add_argument("--modo", choices=("check", "run"), required=True)
    s.add_argument("--dev", required=True)
    s.add_argument("--uid", type=int, required=True)
    s = sub.add_parser("f3")
    s.add_argument("--dev", required=True)
    s.add_argument("--modo", choices=("rapido", "completo"), required=True)
    s.add_argument("--confirmar", required=True)
    s.add_argument("--uid", type=int, required=True)
    s = sub.add_parser("f3-trabalho")  # interno: so a unidade systemd do F3 chama
    s.add_argument("--dev", required=True)
    s.add_argument("--modo", choices=("rapido", "completo"), required=True)
    s.add_argument("--confirmar", required=True)
    s.add_argument("--log", required=True)
    a = a.parse_args(argv)
    acoes = acoes or Acoes()
    try:
        if a.acao != "estado" and os.geteuid() != 0:
            raise Recusa("Esta ação precisa de root (a janela a chama pelo pkexec).")
        acao = {
            "iommufd": lambda: acoes.iommufd(),
            "dependencias": lambda: acoes.dependencias(a.multiverse),
            "preparar": lambda: acoes.preparar(a.dev, a.aceitar_id),
            "desfazer": lambda: acoes.desfazer(a.dev),
            "executor": lambda: acoes.executor(a.modo, a.dev, a.uid),
            "smart": lambda: acoes.smart(a.dev),
            "apst": lambda: acoes.apst(),
            "f3": lambda: acoes.f3(a.dev, a.modo, a.confirmar, a.uid),
            "f3-trabalho": lambda: acoes.f3_trabalho(a.dev, a.modo, a.confirmar, a.log),
            "estado": lambda: acoes.estado(),
        }[a.acao]
        r = dict(acao(), ok=True)
    except Recusa as e:
        r = {"ok": False, "mensagem": str(e)}
    except OSError as e:
        r = {"ok": False, "mensagem": f"Erro do sistema: {e}"}
    print(json.dumps(r, ensure_ascii=False), flush=True)
    return 0 if r["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())

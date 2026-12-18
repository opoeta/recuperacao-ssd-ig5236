"""Testa tools/acoes_root.py com um /sys falso e programas falsos (sem root, sem hardware)."""
import contextlib, io, json, os, shutil, sys, tempfile, unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools"))
import acoes_root as A

DEV, PORTA = "0000:02:00.0", "0000:00:01.0"


class Arvore:
    """Monta um /sys, /dev e /proc falsos com um SSD InnoGrit ligado ao driver 'driver'."""

    def __init__(self, raiz, did="5636", driver="nvme", montado=False, vfio=False):
        self.raiz = raiz
        self.sys, self.dev, self.proc = (os.path.join(raiz, x) for x in ("sys", "dev", "proc"))
        devs = os.path.join(self.sys, "bus/pci/devices")
        real = os.path.join(self.sys, "devices/pci0000:00", PORTA, DEV)
        os.makedirs(os.path.join(real, "power"))
        os.makedirs(devs)
        os.symlink(real, os.path.join(devs, DEV))
        for arq, v in (("vendor", "0x1dbe"), ("device", "0x" + did), ("power_state", "D0"),
                       ("driver_override", "(null)"), ("d3cold_allowed", "1"), ("power/control", "auto")):
            self.escreve(os.path.join(real, arq), v)
        for drv in ("nvme", "vfio-pci"):
            d = os.path.join(self.sys, "bus/pci/drivers", drv)
            os.makedirs(d)
            self.escreve(os.path.join(d, "unbind"), "")
            self.escreve(os.path.join(d, "bind"), "")
        self.escreve(os.path.join(self.sys, "bus/pci/drivers_probe"), "")
        if driver:
            os.symlink(os.path.join(self.sys, "bus/pci/drivers", driver), os.path.join(real, "driver"))
        if driver == "nvme":
            ctrl = os.path.join(real, "nvme", "nvme0")
            os.makedirs(os.path.join(ctrl, "nvme0n1"))
            self.escreve(os.path.join(ctrl, "nvme0n1", "size"), "4194304")
            bloco = os.path.join(self.sys, "block", "nvme0n1")
            os.makedirs(os.path.dirname(bloco))
            os.symlink(os.path.join(ctrl, "nvme0n1"), bloco)
            self.escreve(os.path.join(ctrl, "nvme0n1", "dev"), "259:0")
            self.escreve(os.path.join(self.dev, "nvme0n1"), "")
            self.escreve(os.path.join(self.dev, "nvme0"), "")
        if vfio:
            os.makedirs(os.path.join(real, "vfio-dev", "vfio0"))
            os.makedirs(os.path.join(self.dev, "vfio/devices"))
            self.escreve(os.path.join(self.dev, "vfio/devices/vfio0"), "")
        os.makedirs(os.path.join(self.proc, "self"))
        linha = "30 1 259:0 / /mnt rw - ext4 /dev/nvme0n1 rw\n" if montado else ""
        self.escreve(os.path.join(self.proc, "self/mountinfo"), "22 1 8:1 / / rw - ext4 /dev/sda1 rw\n" + linha)
        self.real = real

    @staticmethod
    def escreve(caminho, valor):
        os.makedirs(os.path.dirname(caminho), exist_ok=True)
        with open(caminho, "w") as f:
            f.write(valor)

    def le(self, *partes):
        with open(os.path.join(self.sys, *partes)) as f:
            return f.read()


class Programas:
    """Registra os programas chamados; 'ativo' simula o executor rodando."""

    def __init__(self, arvore=None, ativo=False, head=A.PIN_PADRAO, diff=0, falha=(), pasta=None, sobra=""):
        self.chamados, self.arvore, self.ativo, self.head, self.diff, self.falha = [], arvore, ativo, head, diff, falha
        self.pasta, self.sobra = pasta, sobra

    def __call__(self, args, timeout=30, vivo=False):
        self.chamados.append(args)
        if args[0] == "systemctl":
            if self.ativo == "erro":
                return 1, "Failed to connect to bus"
            return (0, "active") if self.ativo is True or args[-1] == self.ativo else (3, "inactive")
        if args[0] == "env" and "unrar" in args:
            return (100, "E: Unable to locate package unrar") if "unrar" in self.falha else (0, "")
        if args[0] in ("env", "add-apt-repository", "update-grub", "smartctl"):
            return (1, "falhou") if args[0] in self.falha else (0, "SMART ok" if args[0] == "smartctl" else "")
        if args[0] == "modprobe":
            if args[1] == "iommufd" and self.arvore:
                Arvore.escreve(os.path.join(self.arvore.dev, "iommu"), "")
            return (1, "falhou") if args[1] in self.falha else (0, "")
        if args[0] == "git":
            return (0, self.head) if "rev-parse" in args else (self.diff, self.sobra)
        if args[0] == "systemd-run":
            if "systemd-run" in self.falha:
                return 1, "erro"
            if self.pasta and "--unit=ig5236-executor" in args:
                Arvore.escreve(os.path.join(self.pasta, "executor.sock"), "")
            return 0, ""
        return 0, ""


class Base(unittest.TestCase):
    def arvore(self, **k):
        raiz = tempfile.mkdtemp(prefix="ig5236-sys-")
        self.addCleanup(shutil.rmtree, raiz, True)
        return Arvore(raiz, **k)

    def acoes(self, arv, **k):
        pasta = os.path.join(arv.raiz, "run")
        os.makedirs(pasta, exist_ok=True)
        prog = Programas(arv, pasta=pasta, **k)
        return A.Acoes(arv.sys, arv.dev, arv.proc, rodar=prog, dormir=lambda s: None, pasta=pasta,
                       grub=os.path.join(arv.raiz, "grub"), logs=os.path.join(arv.raiz, "logs"),
                       fw_root=os.path.join(arv.raiz, "var", "firmware")), prog


class Preparar(Base):
    def test_liga_ao_vfio_como_o_script_04(self):
        arv = self.arvore()
        ac, prog = self.acoes(arv)
        # o bind "cria" o vfio-dev, como o kernel faria
        orig = A.escreve

        def escreve(caminho, valor):
            orig(caminho, valor)
            if caminho.endswith("vfio-pci/bind"):
                os.makedirs(os.path.join(arv.real, "vfio-dev", "vfio3"))
                Arvore.escreve(os.path.join(arv.dev, "vfio/devices/vfio3"), "")
        with mock.patch.object(A, "escreve", escreve), contextlib.redirect_stdout(io.StringIO()):
            r = ac.preparar(DEV)
        self.assertTrue(r["cdev"].endswith("vfio/devices/vfio3"))
        self.assertEqual(arv.le("bus/pci/drivers/nvme/unbind"), DEV)
        self.assertEqual(arv.le("bus/pci/drivers/vfio-pci/bind"), DEV)
        self.assertEqual(arv.le("bus/pci/devices", DEV, "driver_override"), "vfio-pci")
        self.assertEqual(arv.le("bus/pci/devices", DEV, "d3cold_allowed"), "0")
        self.assertEqual(arv.le("bus/pci/devices", DEV, "power/control"), "on")
        self.assertIn(["modprobe", "vfio-pci"], prog.chamados)
        self.assertIn(["modprobe", "iommufd"], prog.chamados)

    def test_disco_montado_e_recusado_sem_tocar_em_nada(self):
        arv = self.arvore(montado=True)
        ac, prog = self.acoes(arv)
        with self.assertRaisesRegex(A.Recusa, "MONTADAS"):
            ac.preparar(DEV)
        self.assertEqual(arv.le("bus/pci/drivers/nvme/unbind"), "")
        self.assertFalse(any(c[0] == "modprobe" for c in prog.chamados))

    def test_id_diferente_de_rom_pede_confirmacao(self):
        arv = self.arvore(did="5236")
        ac, _ = self.acoes(arv)
        with self.assertRaisesRegex(A.Recusa, "1dbe:5236"):
            ac.preparar(DEV)
        self.assertEqual(arv.le("bus/pci/drivers/nvme/unbind"), "")

    def test_nao_mexe_com_executor_rodando(self):
        arv = self.arvore()
        ac, _ = self.acoes(arv, ativo=True)
        for f in (lambda: ac.preparar(DEV), lambda: ac.desfazer(DEV)):
            with self.assertRaisesRegex(A.Recusa, "executor está rodando"):
                f()
        self.assertEqual(arv.le("bus/pci/drivers/nvme/unbind"), "")

    def test_endereco_invalido_ou_de_outro_fabricante(self):
        arv = self.arvore()
        ac, _ = self.acoes(arv)
        for end in ("../../etc", "0000:02:00.0/../x", "", "0000:02:00.9"):
            with self.assertRaisesRegex(A.Recusa, "inválido"):
                ac.confere_dev(end)
        Arvore.escreve(os.path.join(arv.real, "vendor"), "0x144d")
        with self.assertRaisesRegex(A.Recusa, "não é um dispositivo InnoGrit"):
            ac.confere_dev(DEV)


class Desfazer(Base):
    def test_devolve_ao_nvme(self):
        arv = self.arvore(driver="vfio-pci", vfio=True)
        ac, prog = self.acoes(arv)
        r = ac.desfazer(DEV)
        self.assertEqual(arv.le("bus/pci/drivers/vfio-pci/unbind"), DEV)
        self.assertEqual(arv.le("bus/pci/devices", DEV, "driver_override"), "\n")
        self.assertEqual(arv.le("bus/pci/drivers_probe"), DEV)
        self.assertIn(["modprobe", "nvme"], prog.chamados)
        self.assertIn("mensagem", r)


class Executor(Base):
    def test_lanca_unidade_systemd_com_o_cdev(self):
        arv = self.arvore(driver="vfio-pci", vfio=True)
        ac, prog = self.acoes(arv)
        with mock.patch.dict(os.environ, {"PKEXEC_UID": "1000"}):
            r = ac.executor("run", DEV, 1000)
        cmd = next(c for c in prog.chamados if c[0] == "systemd-run")
        self.assertIn(f"--unit={A.UNIDADE}", cmd)
        self.assertIn(f"--setenv=NETAC_CDEV={os.path.join(arv.dev, 'vfio/devices/vfio0')}", cmd)
        self.assertEqual(cmd[cmd.index("--modo") + 1], "run")
        self.assertEqual(cmd[cmd.index("--uid") + 1], "1000")
        self.assertEqual(cmd[cmd.index("--dev") + 1], DEV)
        self.assertTrue(r["socket"].startswith(ac.pasta))
        # protegido contra stop/kill/OOM e contra desligar ou suspender no meio
        for p in ("--property=TimeoutStopSec=infinity", "--property=SendSIGKILL=no", "--property=OOMScoreAdjust=-1000"):
            self.assertIn(p, cmd)
        self.assertIn("systemd-inhibit", cmd)
        self.assertIn("--mode=block", cmd)
        self.assertIn("-I", cmd)

    def test_so_diz_ok_quando_o_socket_aparece(self):
        arv = self.arvore(driver="vfio-pci", vfio=True)
        ac, prog = self.acoes(arv)
        prog.pasta = None  # o executor "morre" antes de abrir o socket
        with self.assertRaisesRegex(A.Recusa, "não abriu"):
            ac.executor("check", DEV, os.getuid())

    def test_executor_fora_do_systemd_e_visto_pela_trava(self):
        import fcntl
        arv = self.arvore(driver="vfio-pci", vfio=True)
        ac, _ = self.acoes(arv)
        fd = os.open(os.path.join(ac.pasta, "executor.lock"), os.O_RDWR | os.O_CREAT, 0o600)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        self.assertTrue(ac.executor_ativo())
        with self.assertRaisesRegex(A.Recusa, "executor está rodando"):
            ac.desfazer(DEV)

    def test_recusas_antes_de_lancar(self):
        casos = [
            (dict(driver="nvme"), {}, "não está ligado ao vfio-pci"),
            (dict(driver="vfio-pci", vfio=True), dict(ativo=True), "Já existe um executor"),
            (dict(driver="vfio-pci", vfio=True), dict(ativo="erro"), "Já existe um executor"),
            (dict(driver="vfio-pci", vfio=True), dict(ativo="ig5236-f3"), "F3"),
            (dict(driver="vfio-pci", vfio=True), dict(head="0" * 40), "versão revisada"),
            (dict(driver="vfio-pci", vfio=True), dict(diff=1), "alterados"),
            (dict(driver="vfio-pci", vfio=True), dict(sobra="?? tools/recovery/mmap.py"), "acrescentados"),
            (dict(driver="vfio-pci", vfio=True), dict(falha=("systemd-run",)), "systemd-run falhou"),
        ]
        for arv_k, prog_k, msg in casos:
            arv = self.arvore(**arv_k)
            ac, prog = self.acoes(arv, **prog_k)
            with self.assertRaisesRegex(A.Recusa, msg):
                ac.executor("check", DEV, os.getuid())
            if "systemd-run" not in prog_k.get("falha", ()):
                self.assertFalse(any(c[0] == "systemd-run" for c in prog.chamados), msg)

    def test_uid_de_outra_pessoa_e_recusado(self):
        arv = self.arvore(driver="vfio-pci", vfio=True)
        ac, _ = self.acoes(arv)
        with mock.patch.dict(os.environ, {"PKEXEC_UID": "1000"}), self.assertRaisesRegex(A.Recusa, "senha"):
            ac.executor("run", DEV, 1001)


class Firmware(Base):
    def test_copia_conferida_vai_para_a_pasta_do_root(self):
        if not A.caminhos.fw_embutido_ok():
            self.skipTest("sem os .fw em firmware/")
        arv = self.arvore(driver="vfio-pci", vfio=True)
        ac, prog = self.acoes(arv)
        with mock.patch.dict(os.environ, {"PKEXEC_UID": str(os.getuid())}):
            ac.executor("run", DEV, os.getuid())
        cmd = next(c for c in prog.chamados if c[0] == "systemd-run")
        self.assertIn(f"--setenv=NETAC_FW_DIR={ac.fw_root}", cmd)
        dados, rel = A.caminhos.le_fw(ac.fw_root)
        self.assertIsNotNone(dados, rel)

    def test_sem_firmware_nao_lanca(self):
        arv = self.arvore(driver="vfio-pci", vfio=True)
        ac, prog = self.acoes(arv)
        with mock.patch.object(A.caminhos, "FW_EMBUTIDO", arv.raiz), \
                self.assertRaisesRegex(A.Recusa, "firmware não está pronto"):
            ac.executor("run", DEV, os.getuid())
        self.assertFalse(any(c[0] == "systemd-run" for c in prog.chamados))

    def test_upstream_instalado_confere_pelo_manifesto(self):
        import hashlib
        arv = self.arvore()
        ac, _ = self.acoes(arv)
        up = os.path.join(arv.raiz, "vendor", "up")
        Arvore.escreve(os.path.join(up, "tools/recovery/netac_pipeline.py"), "codigo")
        man = {"arquivos": {"tools/recovery/netac_pipeline.py": hashlib.sha256(b"codigo").hexdigest()}}
        Arvore.escreve(os.path.join(arv.raiz, "vendor", "manifesto-upstream.json"), json.dumps(man))
        ac.confere_upstream(up)
        Arvore.escreve(os.path.join(up, "tools/recovery/mmap.py"), "intruso")
        with self.assertRaisesRegex(A.Recusa, "a mais"):
            ac.confere_upstream(up)
        os.unlink(os.path.join(up, "tools/recovery/mmap.py"))
        Arvore.escreve(os.path.join(up, "tools/recovery/netac_pipeline.py"), "mudado")
        with self.assertRaisesRegex(A.Recusa, "alterado"):
            ac.confere_upstream(up)


class Seguranca(Base):
    def test_desfazer_nao_solta_disco_no_nvme(self):
        arv = self.arvore(did="5236")  # SSD saudavel, talvez o disco do sistema
        ac, _ = self.acoes(arv)
        with self.assertRaisesRegex(A.Recusa, "já está no driver nvme"):
            ac.desfazer(DEV)
        self.assertEqual(arv.le("bus/pci/drivers/nvme/unbind"), "")

    def test_preparar_recusa_disco_com_holder_ou_ocupado(self):
        arv = self.arvore()
        os.makedirs(os.path.join(arv.sys, "block/nvme0n1/holders/dm-0"))
        ac, _ = self.acoes(arv)
        with self.assertRaisesRegex(A.Recusa, "LVM, RAID"):
            ac.preparar(DEV)
        arv2 = self.arvore()
        ac2, _ = self.acoes(arv2)
        ocupado = OSError(16, "Device or resource busy")
        real_open = os.open

        def abre(caminho, flags, *a):
            if caminho.endswith("nvme0n1") and flags & os.O_EXCL:
                raise ocupado
            return real_open(caminho, flags, *a)
        with mock.patch.object(A.os, "open", abre), self.assertRaisesRegex(A.Recusa, "em uso pelo sistema"):
            ac2.preparar(DEV)
        for a in (arv, arv2):
            self.assertEqual(a.le("bus/pci/drivers/nvme/unbind"), "")


class PosRecuperacao(Base):
    def test_f3_exige_o_nome_do_disco_e_lanca_a_unidade(self):
        arv = self.arvore(did="5236")
        ac, prog = self.acoes(arv)
        with self.assertRaisesRegex(A.Recusa, "nvme0n1"):
            ac.f3(DEV, "rapido", "nvme1n1", os.getuid())
        self.assertFalse(any(c[0] == "systemd-run" for c in prog.chamados))
        r = ac.f3(DEV, "rapido", "nvme0n1", os.getuid())
        cmd = next(c for c in prog.chamados if c[0] == "systemd-run")
        self.assertIn("--unit=ig5236-f3", cmd)
        self.assertEqual(cmd[cmd.index("--confirmar") + 1], "nvme0n1")
        self.assertTrue(os.path.basename(r["log"]).startswith("f3-"))

    def test_so_velocidade_usa_a_mesma_unidade_e_confirmacao(self):
        ac, prog = self.acoes(self.arvore(did="5236"))
        with self.assertRaisesRegex(A.Recusa, "nvme0n1"):
            ac.f3(DEV, "velocidade", "sda", os.getuid())
        r = ac.f3(DEV, "velocidade", "nvme0n1", os.getuid())
        cmd = next(c for c in prog.chamados if c[0] == "systemd-run")
        self.assertEqual(cmd[cmd.index("--modo") + 1], "velocidade")
        self.assertIn("Medição de velocidade", r["mensagem"])
        with self.assertRaisesRegex(A.Recusa, "modo"):
            ac.f3(DEV, "turbo", "nvme0n1", os.getuid())

    def test_f3_recusa_montado_e_vfio(self):
        ac, _ = self.acoes(self.arvore(did="5236", montado=True))
        with self.assertRaisesRegex(A.Recusa, "MONTADAS"):
            ac.f3(DEV, "rapido", "nvme0n1", os.getuid())
        ac, _ = self.acoes(self.arvore(driver="vfio-pci", vfio=True))
        with self.assertRaisesRegex(A.Recusa, "driver nvme"):
            ac.f3(DEV, "rapido", "nvme0n1", os.getuid())

    def test_apst_edita_com_backup_e_restaura_se_falhar(self):
        arv = self.arvore()
        ac, prog = self.acoes(arv)
        orig = 'GRUB_DEFAULT=0\nGRUB_CMDLINE_LINUX_DEFAULT="quiet splash"\nGRUB_CMDLINE_LINUX=""\n'
        Arvore.escreve(ac.grub, orig)
        r = ac.apst()
        with open(ac.grub) as f:
            self.assertIn('GRUB_CMDLINE_LINUX_DEFAULT="quiet splash nvme_core.default_ps_max_latency_us=0"', f.read())
        with open(r["backup"]) as f:
            self.assertEqual(f.read(), orig)
        self.assertFalse(ac.apst()["mudou"])
        Arvore.escreve(ac.grub, orig)
        prog.falha = ("update-grub",)
        with self.assertRaisesRegex(A.Recusa, "restaurado"):
            ac.apst()
        with open(ac.grub) as f:
            self.assertEqual(f.read(), orig)

    def test_smart_e_dependencias(self):
        ac, prog = self.acoes(self.arvore(did="5236"))
        self.assertEqual(ac.smart(DEV)["texto"], "SMART ok")
        self.assertTrue(prog.chamados[-1][-1].endswith("/nvme0"))
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertFalse(ac.dependencias()["falta_unrar"])
            prog.falha = ("unrar",)
            self.assertTrue(ac.dependencias()["falta_unrar"])
            ac.dependencias(multiverse=True)
        self.assertIn(["add-apt-repository", "-y", "multiverse"], prog.chamados)


class LinhaDeComando(Base):
    def roda(self, argv, acoes, euid=0):
        saida = io.StringIO()
        with mock.patch.object(A.os, "geteuid", lambda: euid), contextlib.redirect_stdout(saida):
            codigo = A.main(argv, acoes)
        return codigo, json.loads(saida.getvalue().strip().splitlines()[-1])

    def test_ultima_linha_e_json_e_codigo_segue_o_ok(self):
        arv = self.arvore(montado=True)
        ac, _ = self.acoes(arv)
        codigo, r = self.roda(["preparar", "--dev", DEV], ac)
        self.assertEqual((codigo, r["ok"]), (1, False))
        codigo, r = self.roda(["estado"], ac, euid=1000)
        self.assertEqual((codigo, r["ok"], r["executor_ativo"]), (0, True, False))

    def test_sem_root_recusa(self):
        arv = self.arvore()
        ac, prog = self.acoes(arv)
        codigo, r = self.roda(["iommufd"], ac, euid=1000)
        self.assertEqual(codigo, 1)
        self.assertIn("root", r["mensagem"])
        self.assertEqual(prog.chamados, [])

    def test_nao_existe_opcao_de_caminho(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            A.main(["preparar", "--dev", DEV, "--sysfs", "/tmp/x"])


if __name__ == "__main__":
    unittest.main()


class Velocidade(Base):
    def json_fio(self, leitura, bps, iops):
        lado = {"bw_bytes": bps, "iops": iops}
        vazio = {"bw_bytes": 0, "iops": 0}
        return json.dumps({"jobs": [{"read": lado if leitura else vazio, "write": vazio if leitura else lado}]})

    def test_le_fio_tolera_avisos(self):
        saida = "aviso: algo\n" + self.json_fio(True, 7e9, 6800) + "\nfio: outro aviso"
        self.assertEqual(A.le_fio(saida, True), (7e9, 6800.0))
        self.assertIsNone(A.le_fio("sem json", True))
        self.assertIsNone(A.le_fio('{"jobs": []}', True))

    def test_mede_as_seis_e_apaga_o_arquivo(self):
        ac, prog = self.acoes(self.arvore(did="5236"))
        ponto = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, ponto, True)
        chamados = []

        def rodar(args, timeout=30, vivo=False):
            chamados.append(args)
            if args[0] == "fio":
                arq = next(a.split("=", 1)[1] for a in args if a.startswith("--filename="))
                self.assertEqual(os.path.dirname(arq), ponto)  # so na particao de teste
                open(arq, "w").close()
                self.assertIn("--direct=1", args)
                modo = next(a.split("=", 1)[1] for a in args if a.startswith("--rw="))
                return 0, self.json_fio("read" in modo, 5e9, 1234)
            return 0, ""
        ac.rodar = rodar
        with contextlib.redirect_stdout(io.StringIO()) as saida:
            r = ac.mede_velocidade(ponto)
        self.assertEqual([c for c, _, _ in r], [v[0] for v in A.VELOCIDADE])
        self.assertIn(["fstrim", ponto], chamados)
        self.assertEqual(os.listdir(ponto), [])
        self.assertIn("VELOCIDADE seq_leitura 5000.0 MB/s 1234 IOPS |", saida.getvalue())

    def test_falha_de_um_teste_nao_para_os_outros(self):
        ac, _ = self.acoes(self.arvore(did="5236"))
        ponto = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, ponto, True)
        ac.rodar = lambda args, timeout=30, vivo=False: (
            (1, "erro") if args[0] == "fio" and "--rw=write" in args else
            (0, self.json_fio(True, 1e9, 10)) if args[0] == "fio" else (0, ""))
        with contextlib.redirect_stdout(io.StringIO()) as saida:
            r = ac.mede_velocidade(ponto)
        self.assertEqual(len(r), len(A.VELOCIDADE) - 1)
        self.assertIn("seq_escrita falhou", saida.getvalue())

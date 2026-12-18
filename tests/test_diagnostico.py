"""Testa tools/diagnostico.py com arvores falsas de /sys, /dev, /proc e /boot (sem hardware).
Uso: python3 -B -m unittest discover tests"""
import contextlib, hashlib, io, json, os, shutil, subprocess, sys, tempfile, time, unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools"))
import diagnostico as D

PIN = "a" * 40
REL = "6.8.0-teste"
CONFIG = "CONFIG_VFIO=m\nCONFIG_VFIO_DEVICE_CDEV=y\nCONFIG_VFIO_PCI=m\nCONFIG_IOMMUFD=m\n"
FW = {"loader": ("loader.fw", b"L" * 100), "programmer": ("prog.fw", b"P" * 200), "rdisk": ("rdisk.fw", b"R" * 300)}


def escreve(caminho, texto="", modo="w"):
    os.makedirs(os.path.dirname(caminho), exist_ok=True)
    with open(caminho, modo) as f:
        f.write(texto)


class Arvore:
    """Maquina falsa: tudo pronto (kernel, IOMMU, /dev/iommu, firmware, upstream), sem SSD."""

    def __init__(self):
        self.tmp = tempfile.mkdtemp(prefix="diag-")
        self.sysfs, self.dev, self.proc, self.boot, self.raiz = (
            os.path.join(self.tmp, n) for n in ("sys", "dev", "proc", "boot", "raiz"))
        for d in (self.sysfs, self.dev, self.proc, self.boot, self.raiz):
            os.makedirs(d)
        self.mounts = ["44 1 259:2 / / rw,relatime shared:1 - ext4 /dev/nvme0n1p2 rw"]
        escreve(self.p("proc/sys/kernel/osrelease"), REL + "\n")
        escreve(self.p("proc/cmdline"), "BOOT_IMAGE=/vmlinuz ro quiet\n")
        escreve(self.p("proc/swaps"), "Filename\tType\tSize\tUsed\tPriority\n")
        escreve(self.p("boot/config-" + REL), CONFIG)
        for g in ("0", "1", "7"):
            os.makedirs(self.p("sys/kernel/iommu_groups", g, "devices"))
        os.makedirs(self.p("sys/class/iommu/dmar0"))
        os.makedirs(self.p("sys/bus/pci/devices"))
        os.makedirs(self.p("sys/class/block"))
        os.makedirs(self.p("sys/block"))
        escreve(self.p("sys/kernel/security/lockdown"), "[none] integrity confidentiality\n")
        escreve(self.p("dev/iommu"))
        self.grava_mounts()
        # repositorio
        escreve(self.p("raiz/scripts/linux/_common.sh"),
                'set -u\nPIN="${NETAC_UPSTREAM_COMMIT:-%s}"\n' % PIN)
        pk = {"nome": "teste", "nand": "YMTC", "pasta": "m2"}
        for k, (nome, dados) in FW.items():
            escreve(self.p("raiz/firmware/m2", nome), dados, "wb")
            pk[k] = {"arquivo": nome, "tamanho_bytes": len(dados), "sha256": hashlib.sha256(dados).hexdigest()}
        escreve(self.p("raiz/firmware/pacote-3SJ11.json"), json.dumps(pk))
        self.up = self.p("raiz/vendor/netac-nv7000-recovery")
        escreve(os.path.join(self.up, ".git/HEAD"), PIN + "\n")
        escreve(os.path.join(self.up, "tools/recovery/netac_pipeline.py"), "# falso\n")

    def p(self, *partes):
        return os.path.join(self.tmp, *partes)

    def apaga(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def grava_mounts(self):
        escreve(self.p("proc/self/mountinfo"), "\n".join(self.mounts) + "\n")

    def ssd(self, end="0000:03:00.0", device="0x5636", driver="nvme", ctrl="nvme1", particoes=0,
            power="D0", grupo="7", vfio="vfio0", no_cdev=True, modelo="MN-5236"):
        """Cria um dispositivo 1dbe na porta 0000:00:1c.0."""
        real = self.p("sys/devices/pci0000:00/0000:00:1c.0", end)
        os.makedirs(real)
        os.symlink(real, self.p("sys/bus/pci/devices", end))
        escreve(os.path.join(real, "vendor"), "0x1dbe\n")
        escreve(os.path.join(real, "device"), device + "\n")
        escreve(os.path.join(real, "power_state"), power + "\n")
        if grupo:
            os.makedirs(self.p("sys/kernel/iommu_groups", grupo, "devices"), exist_ok=True)
            os.symlink(real, self.p("sys/kernel/iommu_groups", grupo, "devices", end))
            os.symlink(self.p("sys/kernel/iommu_groups", grupo), os.path.join(real, "iommu_group"))
        if driver:
            os.makedirs(self.p("sys/bus/pci/drivers", driver), exist_ok=True)
            os.symlink(self.p("sys/bus/pci/drivers", driver), os.path.join(real, "driver"))
        if driver == "nvme":
            cdir = os.path.join(real, "nvme", ctrl)
            escreve(os.path.join(cdir, "model"), modelo + "\n")
            escreve(os.path.join(cdir, "serial"), "SSD-5236\n")
            escreve(os.path.join(cdir, "firmware_rev"), "2.0.0.3\n")
            ns = ctrl + "n1"
            self.bloco(os.path.join(cdir, ns), ns, "259:10", 4194304)
            for i in range(1, particoes + 1):
                self.bloco(os.path.join(cdir, ns, "%sp%d" % (ns, i)), "%sp%d" % (ns, i), "259:%d" % (10 + i), 2048)
        if driver == "vfio-pci" and vfio:
            os.makedirs(os.path.join(real, "vfio-dev", vfio))
            if no_cdev:
                escreve(self.p("dev/vfio/devices", vfio))
        return real

    def bloco(self, real, nome, num, setores):
        os.makedirs(os.path.join(real, "holders"))
        escreve(os.path.join(real, "dev"), num + "\n")
        escreve(os.path.join(real, "size"), "%d\n" % setores)
        os.symlink(real, self.p("sys/class/block", nome))

    def monta(self, num, ponto, fonte):
        self.mounts.append("90 44 %s / %s rw - ext4 %s rw" % (num, ponto, fonte))
        self.grava_mounts()


class Base(unittest.TestCase):
    def setUp(self):
        self.a = Arvore()
        self.addCleanup(self.a.apaga)
        self.git = {"rev-parse": (0, PIN), "diff": (0, "")}
        self.falta = set()
        self.gi = {"Gtk": ["4.0", "3.0"], "Adw": ["1"]}
        for alvo, novo in (("_git", lambda args, onde: self.git[args[0]]),
                           ("_which", lambda p: None if p in self.falta else "/usr/bin/" + p),
                           ("_gi_versoes", lambda: self.gi)):
            m = mock.patch.object(D, alvo, novo)
            m.start()
            self.addCleanup(m.stop)

    def rodar(self):
        a = self.a
        itens = D.rodar(raiz=a.raiz, sysfs=a.sysfs, dev=a.dev, proc=a.proc, boot=a.boot)
        return {i["id"]: i for i in itens}

    def devs(self):
        return D.dispositivos(self.a.sysfs, self.a.dev, self.a.proc)

    def estado(self, id_):
        return self.rodar()[id_]["estado"]


class TestFormato(Base):
    def test_itens_na_ordem_e_com_todos_os_campos(self):
        a = self.a
        itens = D.rodar(raiz=a.raiz, sysfs=a.sysfs, dev=a.dev, proc=a.proc, boot=a.boot)
        self.assertEqual([(i["id"], i["titulo"]) for i in itens], D.ITENS)
        for i in itens:
            self.assertEqual(set(i), {"id", "titulo", "estado", "detalhe", "correcao"})
            self.assertIn(i["estado"], ("ok", "aviso", "erro", "info"))
            self.assertTrue(i["detalhe"] and isinstance(i["detalhe"], str))
            self.assertTrue(i["correcao"] is None or isinstance(i["correcao"], str))
            if i["estado"] in ("aviso", "erro"):
                self.assertTrue(i["correcao"], i["id"])
        json.dumps(itens)

    def test_titulos_em_portugues_e_sem_comandos(self):
        for _, titulo in D.ITENS:
            self.assertEqual(TestTextosParaLeigos.problemas(titulo), [], titulo)
        self.assertEqual(dict(D.ITENS)["programas"], "Programas necessários")

    def test_maquina_pronta_com_ssd_no_vfio(self):
        self.a.ssd(driver="vfio-pci")
        r = self.rodar()
        self.assertEqual({k: v["estado"] for k, v in r.items() if v["estado"] not in ("ok", "info")}, {})
        self.assertEqual(D.resumo(list(r.values())), "Pronto para recuperar.")

    def test_arvore_vazia_nao_levanta(self):
        vazio = self.a.p("nada")
        itens = D.rodar(raiz=vazio, sysfs=vazio, dev=vazio, proc=vazio, boot=vazio)
        self.assertEqual(len(itens), len(D.ITENS))
        self.assertEqual(D.dispositivos(vazio, vazio, vazio), [])
        r = {i["id"]: i["estado"] for i in itens}
        self.assertEqual((r["iommu"], r["dispositivo"], r["firmware"], r["upstream"]), ("erro",) * 4)
        self.assertIn(r["kernel"], ("aviso", "erro"))

    def test_item_quebrado_vira_erro_e_nao_derruba_os_outros(self):
        with mock.patch.dict(D._FUNCOES, {"iommu": lambda c: 1 / 0}):
            r = self.rodar()
        self.assertEqual(r["iommu"]["estado"], "erro")
        self.assertIn("ZeroDivisionError", r["iommu"]["detalhe"])
        self.assertEqual(r["kernel"]["estado"], "ok")

    def test_dispositivos_quebrado_devolve_lista_vazia(self):
        with mock.patch.object(D, "_dispositivos", side_effect=RuntimeError("x")):
            self.assertEqual(self.devs(), [])
            self.assertEqual(self.estado("dispositivo"), "erro")

    def test_nao_escreve_na_arvore(self):
        self.a.ssd(particoes=1)

        def foto():
            return sorted((r, tuple(sorted(d)), tuple(sorted(f))) for r, d, f in os.walk(self.a.tmp))
        antes = foto()
        self.rodar()
        self.devs()
        self.assertEqual(foto(), antes)


class TestTextosParaLeigos(Base):
    """O que a janela mostra (titulo e detalhe) e para leigos: portugues com acento, sem comandos."""
    PROIBIDOS = ("scripts/linux", ".sh", "sudo ", "modprobe", "lspci -", "lsblk -", "git -C", "apt install")
    SEM_ACENTO = ("nao", "voce", "particoes", "necessarios", "modulo", "versao")

    @classmethod
    def problemas(cls, texto):
        import re
        achados = [p for p in cls.PROIBIDOS if p in texto]
        return achados + re.findall(r"\b(?:%s)\b" % "|".join(cls.SEM_ACENTO), texto, re.I)

    def confere(self, cenario, ids=None):
        r = self.rodar()
        for i in r.values():
            if ids is None or i["id"] in ids:
                for campo in ("titulo", "detalhe"):
                    self.assertEqual(self.problemas(i[campo]), [], "%s/%s/%s: %s" % (cenario, i["id"], campo, i[campo]))
        return r

    def test_o_conferidor_pega_os_textos_antigos(self):
        for ruim in ("O modulo iommufd esta carregado, mas /dev/iommu nao existe.", "Programas necessarios",
                     "Rode scripts/linux/04-preparar-vfio.sh", "desfazer-vfio.sh", "sudo modprobe iommufd",
                     "Nao consegui ler a versao do kernel.", "SSD sem particoes montadas", "Se voce quiser"):
            self.assertTrue(self.problemas(ruim), ruim)
        self.assertEqual(self.problemas("O módulo não está ativo. Faltam: git, sudo, lsblk."), [])

    def test_sem_ssd_e_com_tudo_faltando(self):
        self.confere("maquina pronta, sem SSD")
        real = self.a.p("sys/devices/pci0000:00/0000:00:14.0/usb2/2-1/2-1:1.0/host4/target4:0:0/4:0:0:0/block/sda")
        escreve(os.path.join(real, "device/model"), "MN-5236\n")
        os.symlink(real, self.a.p("sys/block/sda"))
        os.remove(self.a.p("dev/iommu"))
        self.falta, self.gi = {"lspci", "sudo", "unrar"}, None
        os.remove(self.a.p("raiz/firmware/m2/prog.fw"))
        escreve(self.a.p("raiz/firmware/m2/loader.fw"), b"", "wb")
        shutil.rmtree(self.a.up)
        escreve(self.a.p("proc/sys/kernel/osrelease"), "5.15.0-91-generic\n")
        escreve(self.a.p("boot/config-5.15.0-91-generic"), "CONFIG_VFIO_PCI=m\nCONFIG_IOMMUFD=m\n")
        escreve(self.a.p("sys/kernel/security/lockdown"), "none [integrity] confidentiality\n")
        escreve(self.a.p("sys/class/power_supply/BAT0/type"), "Battery\n")
        r = self.confere("tudo faltando")
        self.assertEqual({k for k, v in r.items() if v["estado"] in ("aviso", "erro")},
                         {"kernel", "vfio_cdev", "iommufd", "dispositivo", "firmware", "upstream", "secure_boot",
                          "energia", "programas", "interface"})
        self.gi = {"Gtk": ["3.0"], "Adw": []}
        self.falta = {"unrar"}
        escreve(self.a.p("boot/config-5.15.0-91-generic"), "CONFIG_VFIO_DEVICE_CDEV=y\n")
        self.confere("sem vfio-pci e sem iommufd no kernel")
        os.makedirs(self.a.p("sys/module/iommufd"))
        shutil.rmtree(self.a.p("sys/kernel/iommu_groups"))
        escreve(self.a.p("proc/cmdline"), "ro quiet intel_iommu=off\n")
        escreve(self.a.p("raiz/firmware/pacote-3SJ11.json"), "{quebrado")
        self.confere("iommu desligado, pacote invalido")
        for arq in ("boot/config-5.15.0-91-generic", "sys/kernel/security/lockdown", "raiz/firmware/pacote-3SJ11.json"):
            os.remove(self.a.p(arq))
        shutil.rmtree(self.a.p("sys/module/iommufd"))
        escreve(self.a.p("proc/sys/kernel/osrelease"), "lixo\n")
        self.confere("sem config do kernel, sem pacote")
        vazio = self.a.p("nada")
        for i in D.rodar(raiz=vazio, sysfs=vazio, dev=vazio, proc=vazio, boot=vazio):
            self.assertEqual(self.problemas(i["titulo"] + " " + i["detalhe"]), [], i)

    def test_ssd_em_cada_situacao(self):
        self.a.ssd(particoes=1)
        self.confere("no nvme")
        self.a.monta("259:11", "/mnt/x", "/dev/nvme1n1p1")
        self.confere("montado")
        os.remove(self.a.p("proc/self/mountinfo"))
        self.confere("sem mountinfo")
        self.a.grava_mounts()
        os.symlink(self.a.tmp, self.a.p("sys/kernel/iommu_groups/7/devices/0000:03:00.1"))
        self.a.ssd(end="0000:04:00.0", ctrl="nvme2", device="0x5236", grupo=None)
        self.confere("dois dispositivos, grupo dividido")
        self.a.ssd(end="0000:05:00.0", device="0x1234", driver=None)
        self.confere("tres dispositivos")

    def test_ssd_sozinho_em_cada_driver(self):
        casos = (("vfio pronto", dict(driver="vfio-pci")), ("vfio sem cdev", dict(driver="vfio-pci", vfio=None)),
                 ("vfio sem no", dict(driver="vfio-pci", no_cdev=False)), ("sem driver", dict(driver=None)),
                 ("driver estranho", dict(driver="pci-stub")), ("d3cold", dict(driver="vfio-pci", power="D3cold")),
                 ("firmware completo", dict(device="0x5236")), ("id estranho", dict(device="0x1234")),
                 ("fora de grupo", dict(grupo=None)))
        for nome, kw in casos:
            self.a = Arvore()  # um SSD sozinho por caso
            self.addCleanup(self.a.apaga)
            self.a.ssd(**kw)
            self.confere(nome)

    def test_upstream_em_cada_situacao(self):
        for nome, git in (("outro commit", {"rev-parse": (0, "c" * 40)}), ("alterado", {"diff": (1, "")}),
                          ("sem git", {"rev-parse": (None, "git não instalado"), "diff": (None, "git não instalado")}),
                          ("git demorou", {"diff": (None, "git demorou demais")}), ("diff falhou", {"diff": (2, "")})):
            self.git = dict({"rev-parse": (0, PIN), "diff": (0, "")}, **git)
            self.assertNotEqual(self.confere(nome, ids=("upstream",))["upstream"]["estado"], "ok", nome)
        self.git = {"rev-parse": (0, PIN), "diff": (0, "")}
        os.remove(os.path.join(self.a.up, "tools/recovery/netac_pipeline.py"))
        self.confere("sem pipeline", ids=("upstream",))
        self.git["rev-parse"] = (1, "")
        os.remove(os.path.join(self.a.up, ".git/HEAD"))
        self.confere("sem HEAD", ids=("upstream",))

    def test_falha_interna_e_resumo(self):
        with mock.patch.dict(D._FUNCOES, {"iommu": lambda c: 1 / 0}):
            r = self.confere("item quebrado")
        self.assertEqual(self.problemas(D.resumo(list(r.values()))), [])
        self.assertEqual(self.problemas(D.resumo(None)), [])


class TestMaquina(Base):
    def test_kernel(self):
        self.assertEqual(self.estado("kernel"), "ok")
        self.assertIn("kernel %s" % REL, self.rodar()["kernel"]["detalhe"])
        for rel, esperado in (("6.6.0", "ok"), ("7.0.0-48-generic", "ok"), ("6.5.13", "erro"),
                              ("5.15.0-91-generic", "erro"), ("lixo", "aviso")):
            escreve(self.a.p("proc/sys/kernel/osrelease"), rel + "\n")
            self.assertEqual(self.estado("kernel"), esperado, rel)

    def test_iommu_desligado(self):
        shutil.rmtree(self.a.p("sys/kernel/iommu_groups"))
        r = self.rodar()["iommu"]
        self.assertEqual(r["estado"], "erro")
        self.assertIn("BIOS", r["correcao"])
        self.assertNotIn("=off", r["correcao"])
        escreve(self.a.p("proc/cmdline"), "ro quiet intel_iommu=off\n")
        self.assertIn("intel_iommu=off", self.rodar()["iommu"]["correcao"])

    def test_iommu_ligado(self):
        r = self.rodar()["iommu"]
        self.assertEqual(r["estado"], "ok")
        self.assertIn("3 grupos", r["detalhe"])
        self.assertIn("dmar0", r["detalhe"])

    def test_iommu_ssd_fora_de_grupo(self):
        self.a.ssd(grupo=None)
        self.assertEqual(self.estado("iommu"), "erro")

    def test_iommu_grupo_dividido(self):
        self.a.ssd()
        os.symlink(self.a.tmp, self.a.p("sys/kernel/iommu_groups/7/devices/0000:03:00.1"))
        r = self.rodar()["iommu"]
        self.assertEqual(r["estado"], "aviso")
        self.assertIn("0000:03:00.1", r["detalhe"])

    def test_vfio_cdev(self):
        self.assertEqual(self.estado("vfio_cdev"), "ok")
        escreve(self.a.p("boot/config-" + REL), "CONFIG_VFIO_PCI=m\n# CONFIG_VFIO_DEVICE_CDEV is not set\n")
        self.assertEqual(self.estado("vfio_cdev"), "erro")
        escreve(self.a.p("boot/config-" + REL), "CONFIG_VFIO_DEVICE_CDEV=y\n")
        self.assertEqual(self.estado("vfio_cdev"), "erro")  # sem vfio-pci
        os.remove(self.a.p("boot/config-" + REL))
        self.assertEqual(self.estado("vfio_cdev"), "aviso")
        os.makedirs(self.a.p("dev/vfio/devices"))
        self.assertEqual(self.estado("vfio_cdev"), "ok")  # o cdev ja esta em uso

    def test_iommufd(self):
        self.assertEqual(self.estado("iommufd"), "ok")
        os.remove(self.a.p("dev/iommu"))
        r = self.rodar()["iommufd"]  # como nesta maquina: modulo existe, nao carregado
        self.assertEqual(r["estado"], "aviso")
        self.assertIn("modprobe iommufd", r["correcao"])
        os.makedirs(self.a.p("sys/module/iommufd"))
        self.assertEqual(self.estado("iommufd"), "erro")  # carregado e sem /dev/iommu
        shutil.rmtree(self.a.p("sys/module/iommufd"))
        escreve(self.a.p("boot/config-" + REL), "CONFIG_VFIO_DEVICE_CDEV=y\n")
        self.assertEqual(self.estado("iommufd"), "erro")  # kernel sem iommufd
        os.remove(self.a.p("boot/config-" + REL))
        self.assertEqual(self.estado("iommufd"), "aviso")  # nao da para saber

    def test_secure_boot_e_lockdown(self):
        r = self.rodar()["secure_boot"]
        self.assertEqual(r["estado"], "ok")
        self.assertIn("Secure Boot não informado", r["detalhe"])
        escreve(self.a.p("sys", D.EFI_SECUREBOOT), b"\x06\x00\x00\x00\x01", "wb")
        r = self.rodar()["secure_boot"]
        self.assertEqual(r["estado"], "ok")
        self.assertIn("Secure Boot ligado", r["detalhe"])
        escreve(self.a.p("sys/kernel/security/lockdown"), "none [integrity] confidentiality\n")
        r = self.rodar()["secure_boot"]
        self.assertEqual(r["estado"], "aviso")
        self.assertIn("integrity", r["detalhe"])
        escreve(self.a.p("sys", D.EFI_SECUREBOOT), b"\x06\x00\x00\x00\x00", "wb")
        self.assertIn("Secure Boot desligado", self.rodar()["secure_boot"]["detalhe"])
        os.remove(self.a.p("sys/kernel/security/lockdown"))
        self.assertEqual(self.estado("secure_boot"), "info")

    def fonte(self, nome, **campos):
        for k, v in campos.items():
            escreve(self.a.p("sys/class/power_supply", nome, k), v + "\n")

    def test_energia(self):
        self.assertEqual(self.estado("energia"), "info")  # desktop
        self.fonte("hidpp_battery_0", type="Battery", scope="Device", status="Discharging")
        self.assertEqual(self.estado("energia"), "info")  # bateria do mouse nao conta
        self.fonte("BAT0", type="Battery", status="Discharging", capacity="40")
        self.fonte("AC", type="Mains", online="0")
        r = self.rodar()["energia"]
        self.assertEqual(r["estado"], "aviso")
        self.assertIn("40%", r["detalhe"])
        self.fonte("AC", online="1")
        self.assertEqual(self.estado("energia"), "ok")
        self.fonte("AC", online="0")
        self.fonte("BAT0", status="Charging")  # carregando por USB-C sem "Mains"
        self.assertEqual(self.estado("energia"), "ok")

    def test_programas(self):
        self.assertEqual(self.estado("programas"), "ok")
        self.falta = {"unrar", "f3write"}
        r = self.rodar()["programas"]
        self.assertEqual(r["estado"], "aviso")
        self.assertIn("unrar", r["detalhe"])
        self.falta = {"lspci", "unrar"}
        r = self.rodar()["programas"]
        self.assertEqual(r["estado"], "erro")
        self.assertIn("lspci", r["detalhe"])
        self.assertIn("unrar", r["detalhe"])
        self.assertIn("botão Instalar os programas", r["correcao"])
        self.assertNotIn("scripts/linux", r["correcao"])

    def test_python(self):
        self.assertEqual(self.estado("python"), "ok")
        with mock.patch.object(D.sys, "version_info", (3, 6, 9, "final", 0)):
            self.assertEqual(self.estado("python"), "erro")

    def test_interface(self):
        self.assertEqual(self.estado("interface"), "ok")
        self.gi = {"Gtk": ["3.0"], "Adw": ["1"]}
        r = self.rodar()["interface"]
        self.assertEqual(r["estado"], "aviso")
        self.assertIn("GTK 4", r["detalhe"])
        self.gi = {"Gtk": ["4.0"], "Adw": []}
        self.assertIn("libadwaita", self.rodar()["interface"]["detalhe"])
        self.gi = None
        r = self.rodar()["interface"]
        self.assertEqual(r["estado"], "aviso")
        self.assertIn("python3-gi", r["correcao"])


class TestDispositivo(Base):
    def test_sem_dispositivo(self):
        r = self.rodar()
        self.assertEqual(self.devs(), [])
        self.assertEqual(r["dispositivo"]["estado"], "erro")
        self.assertIn("Nenhum SSD InnoGrit encontrado", r["dispositivo"]["detalhe"])
        self.assertIn("USB-NVMe não serve", r["dispositivo"]["correcao"])
        self.assertEqual((r["driver"]["estado"], r["montagem"]["estado"]), ("info", "info"))
        self.assertIn("SSD InnoGrit", D.resumo(list(r.values())))
        self.assertTrue(D.resumo(list(r.values())).startswith("Ainda não dá"))

    def test_outros_vendors_sao_ignorados(self):
        real = self.a.p("sys/devices/pci0000:00/0000:00:06.0/0000:02:00.0")
        escreve(os.path.join(real, "vendor"), "0x144d\n")
        escreve(os.path.join(real, "device"), "0xa808\n")
        os.symlink(real, self.a.p("sys/bus/pci/devices/0000:02:00.0"))
        self.assertEqual(self.devs(), [])

    def test_disco_usb_e_apontado(self):
        real = self.a.p("sys/devices/pci0000:00/0000:00:14.0/usb2/2-1/2-1:1.0/host4/target4:0:0/4:0:0:0/block/sda")
        escreve(os.path.join(real, "device/model"), "MN-5236\n")
        os.symlink(real, self.a.p("sys/block/sda"))
        r = self.rodar()["dispositivo"]
        self.assertEqual(r["estado"], "erro")
        self.assertIn("sda (MN-5236)", r["detalhe"])
        self.assertIn("USB não serve", r["detalhe"])
        self.assertTrue(r["correcao"].startswith("Adaptador USB-NVMe NÃO serve"))

    def test_rom_mode_no_nvme(self):
        self.a.ssd(particoes=0)
        (d,) = self.devs()
        self.assertEqual((d["endereco"], d["id"], d["driver"], d["rom_mode"]),
                         ("0000:03:00.0", "1dbe:5636", "nvme", True))
        self.assertEqual((d["porta"], d["nvme"], d["modelo"], d["firmware_rev"], d["power_state"]),
                         ("0000:00:1c.0", "nvme1", "MN-5236", "2.0.0.3", "D0"))
        self.assertEqual(d["blocos"], [{"nome": "nvme1n1", "tamanho_bytes": 4194304 * 512, "montagens": []}])
        self.assertEqual((d["montado"], d["montagens_conferidas"], d["cdev"], d["cdev_existe"]),
                         (False, True, None, False))
        self.assertEqual((d["grupo_iommu"], d["grupo_iommu_outros"]), ("7", []))
        r = self.rodar()
        self.assertEqual(r["dispositivo"]["estado"], "ok")
        self.assertIn("ROM mode", r["dispositivo"]["detalhe"])
        self.assertIn("0000:03:00.0 [1dbe:5636] MN-5236", r["dispositivo"]["detalhe"])
        self.assertIn("porta 0000:00:1c.0", r["dispositivo"]["detalhe"])
        self.assertEqual(r["driver"]["estado"], "info")
        self.assertIn("0000:03:00.0 no driver nvme, nvme1", r["driver"]["detalhe"])
        self.assertEqual(r["driver"]["correcao"], "Use o botão Preparar o SSD no aplicativo.")
        self.assertEqual(r["montagem"]["estado"], "ok")
        self.assertTrue(D.resumo(list(r.values())).startswith("Pronto para recuperar"))

    def test_rom_mode_no_vfio(self):
        self.a.ssd(driver="vfio-pci", vfio="vfio3")
        (d,) = self.devs()
        self.assertEqual((d["driver"], d["rom_mode"], d["nvme"], d["blocos"]), ("vfio-pci", True, None, []))
        self.assertEqual(d["cdev"], os.path.join(self.a.dev, "vfio/devices/vfio3"))
        self.assertTrue(d["cdev_existe"])
        r = self.rodar()
        self.assertEqual(r["driver"]["estado"], "ok")
        self.assertIn("vfio3", r["driver"]["detalhe"])
        self.assertIn("0000:03:00.0 no vfio-pci", r["driver"]["detalhe"])
        self.assertEqual(r["montagem"]["estado"], "ok")

    def test_vfio_sem_cdev(self):
        self.a.ssd(driver="vfio-pci", vfio=None)
        self.assertEqual(self.estado("driver"), "erro")

    def test_vfio_sem_no_em_dev(self):
        self.a.ssd(driver="vfio-pci", no_cdev=False)
        (d,) = self.devs()
        self.assertFalse(d["cdev_existe"])
        self.assertEqual(self.estado("driver"), "erro")

    def test_sem_driver_e_driver_estranho(self):
        self.a.ssd(driver=None)
        self.assertIsNone(self.devs()[0]["driver"])
        self.assertEqual(self.estado("driver"), "aviso")
        os.makedirs(self.a.p("sys/bus/pci/drivers/pci-stub"))
        os.symlink(self.a.p("sys/bus/pci/drivers/pci-stub"), self.a.p("sys/bus/pci/devices/0000:03:00.0/driver"))
        r = self.rodar()["driver"]
        self.assertEqual(r["estado"], "aviso")
        self.assertIn("pci-stub", r["detalhe"])

    def test_firmware_travado(self):
        # 1dbe:5236 sem driver, com o nvme carregado: o nvme tentou no boot e desistiu (Device not ready)
        self.a.ssd(device="0x5236", driver=None, ctrl=None, modelo=None)
        os.makedirs(self.a.p("sys/module/nvme"))
        (d,) = self.devs()
        self.assertTrue(d["travado"])
        r = self.rodar()
        self.assertEqual(r["dispositivo"]["estado"], "erro")
        self.assertIn("não ficou pronto", r["dispositivo"]["detalhe"])
        self.assertIn("ROM mode", r["dispositivo"]["detalhe"])
        self.assertEqual(r["driver"]["estado"], "erro")
        self.assertIn("Não prepare", r["driver"]["detalhe"])

    def test_rom_sem_driver_nao_e_travado(self):
        self.a.ssd(driver=None)
        os.makedirs(self.a.p("sys/module/nvme"))
        self.assertFalse(self.devs()[0]["travado"])
        self.assertEqual(self.estado("driver"), "aviso")

    def test_d3cold(self):
        self.a.ssd(driver="vfio-pci", power="D3cold")
        r = self.rodar()["driver"]
        self.assertEqual(r["estado"], "erro")
        self.assertIn("Corte total de energia", r["correcao"])
        self.assertIn("NÃO use remove/rescan", r["correcao"])
        self.assertIn("0000:03:00.0, power_state D3cold", r["detalhe"])

    def test_id_de_firmware_completo(self):
        self.a.ssd(device="0x5236", modelo="Netac NVMe SSD 2TB")
        (d,) = self.devs()
        self.assertEqual((d["id"], d["rom_mode"]), ("1dbe:5236", False))
        r = self.rodar()["dispositivo"]
        self.assertEqual(r["estado"], "aviso")
        self.assertIn("firmware completo", r["detalhe"])

    def test_id_desconhecido(self):
        self.a.ssd(device="0x1234")
        self.assertEqual(self.estado("dispositivo"), "aviso")

    def test_dois_dispositivos(self):
        self.a.ssd()
        self.a.ssd(end="0000:04:00.0", ctrl="nvme2", device="0x5236", particoes=1)
        self.a.monta("259:11", "/", "/dev/nvme2n1p1")
        self.assertEqual([d["endereco"] for d in self.devs()], ["0000:03:00.0", "0000:04:00.0"])
        r = self.rodar()
        self.assertEqual(r["dispositivo"]["estado"], "aviso")
        self.assertIn("NETAC_DEV", r["dispositivo"]["correcao"])
        self.assertEqual(r["montagem"]["estado"], "erro")  # vale o pior dos dois
        self.assertIn("0000:04:00.0", r["montagem"]["detalhe"])


class TestMontagem(Base):
    def test_particao_montada(self):
        self.a.ssd(particoes=2)
        self.a.monta("259:12", "/mnt/meu\\040disco", "/dev/nvme1n1p2")
        (d,) = self.devs()
        self.assertTrue(d["montado"])
        self.assertEqual({b["nome"]: b["montagens"] for b in d["blocos"]},
                         {"nvme1n1": [], "nvme1n1p1": [], "nvme1n1p2": ["/mnt/meu disco"]})
        r = self.rodar()
        self.assertEqual(r["montagem"]["estado"], "erro")
        self.assertIn("nvme1n1p2 em /mnt/meu disco", r["montagem"]["detalhe"])
        self.assertIn("0000:03:00.0", r["montagem"]["detalhe"])
        self.assertIn("NÃO use este disco", r["montagem"]["correcao"])
        self.assertIn("Uso do SSD pelo sistema", D.resumo(list(r.values())))

    def test_disco_do_sistema_de_outro_fabricante_nao_conta(self):
        self.a.ssd(particoes=1)  # a raiz esta em nvme0n1p2 (259:2), que nao e deste SSD
        self.assertFalse(self.devs()[0]["montado"])
        self.assertEqual(self.estado("montagem"), "ok")

    def test_montagem_achada_pelo_nome_quando_o_numero_nao_bate(self):
        self.a.ssd(particoes=1)
        self.a.monta("0:55", "/dados", "/dev/nvme1n1p1")  # btrfs usa numero anonimo
        self.assertEqual(self.estado("montagem"), "erro")

    def test_swap(self):
        self.a.ssd(particoes=1)
        escreve(self.a.p("proc/swaps"), "Filename\tType\tSize\tUsed\tPriority\n/dev/nvme1n1p1 partition 1 0 -2\n")
        self.assertEqual(self.devs()[0]["blocos"][1]["montagens"], ["[swap]"])
        self.assertEqual(self.estado("montagem"), "erro")

    def test_luks_ou_lvm_em_cima_da_particao(self):
        real = self.a.ssd(particoes=1)
        dm = self.a.p("sys/devices/virtual/block/dm-0")
        self.a.bloco(dm, "dm-0", "252:0", 1000)
        os.symlink(dm, os.path.join(real, "nvme/nvme1/nvme1n1/nvme1n1p1/holders/dm-0"))
        self.a.monta("252:0", "/home", "/dev/mapper/cripto")
        (d,) = self.devs()
        self.assertEqual([b["nome"] for b in d["blocos"]], ["nvme1n1", "nvme1n1p1", "dm-0"])
        self.assertEqual(d["blocos"][2]["montagens"], ["/home"])
        self.assertEqual(self.estado("montagem"), "erro")

    def test_multipath_nvme0c0n1(self):
        real = self.a.ssd(driver=None)
        os.makedirs(self.a.p("sys/bus/pci/drivers/nvme"))
        os.symlink(self.a.p("sys/bus/pci/drivers/nvme"), os.path.join(real, "driver"))
        os.makedirs(os.path.join(real, "nvme/nvme1/nvme1c1n1"))
        sub = self.a.p("sys/devices/virtual/nvme-subsystem/nvme-subsys1/nvme1n1")
        self.a.bloco(sub, "nvme1n1", "259:10", 100)
        self.a.bloco(os.path.join(sub, "nvme1n1p1"), "nvme1n1p1", "259:11", 50)
        self.a.monta("259:11", "/mnt/x", "/dev/nvme1n1p1")
        self.assertEqual([b["nome"] for b in self.devs()[0]["blocos"]], ["nvme1n1", "nvme1n1p1"])
        self.assertEqual(self.estado("montagem"), "erro")

    def test_sem_mountinfo_nao_afirma_que_esta_livre(self):
        self.a.ssd(particoes=1)
        os.remove(self.a.p("proc/self/mountinfo"))
        (d,) = self.devs()
        self.assertFalse(d["montagens_conferidas"])
        r = self.rodar()["montagem"]
        self.assertEqual(r["estado"], "erro")
        self.assertIn("lsblk", r["correcao"])

    def test_sem_mountinfo_usa_proc_mounts(self):
        self.a.ssd(particoes=1)
        os.remove(self.a.p("proc/self/mountinfo"))
        escreve(self.a.p("proc/mounts"), "/dev/nvme1n1p1 /mnt/y ext4 rw 0 0\n")
        (d,) = self.devs()
        self.assertTrue(d["montagens_conferidas"] and d["montado"])


class TestFirmware(Base):
    def test_confere(self):
        r = self.rodar()["firmware"]
        self.assertEqual(r["estado"], "ok")
        self.assertIn("YMTC", r["detalhe"])

    def test_faltando(self):
        os.remove(self.a.p("raiz/firmware/m2/prog.fw"))
        r = self.rodar()["firmware"]
        self.assertEqual(r["estado"], "erro")
        self.assertIn("Faltando: programmer.", r["detalhe"])
        self.assertIn(self.a.p("raiz/firmware/m2"), r["detalhe"])
        self.assertIn("botão de baixar e conferir o firmware", r["correcao"])
        self.assertNotIn("scripts/linux", r["correcao"])

    def test_hash_diferente_com_o_mesmo_tamanho(self):
        escreve(self.a.p("raiz/firmware/m2/rdisk.fw"), b"X" * 300, "wb")
        r = self.rodar()["firmware"]
        self.assertEqual(r["estado"], "erro")
        self.assertIn("diferente do esperado: rdisk.", r["detalhe"])
        self.assertNotIn("Faltando", r["detalhe"])
        self.assertIn("NÃO prossiga", r["correcao"])

    def test_arquivo_vazio_e_arquivo_maior(self):
        escreve(self.a.p("raiz/firmware/m2/loader.fw"), b"", "wb")
        escreve(self.a.p("raiz/firmware/m2/prog.fw"), b"P" * 201, "wb")
        r = self.rodar()["firmware"]
        self.assertEqual(r["estado"], "erro")
        self.assertIn("diferente do esperado: loader, programmer.", r["detalhe"])
        self.assertIn("arquivo vazio", r["detalhe"])
        self.assertIn("unrar", r["correcao"])

    def test_sem_pacote_e_pacote_invalido(self):
        escreve(self.a.p("raiz/firmware/pacote-3SJ11.json"), "{nao e json")
        self.assertEqual(self.estado("firmware"), "erro")
        escreve(self.a.p("raiz/firmware/pacote-3SJ11.json"), '{"pasta": "m2"}')
        self.assertEqual(self.estado("firmware"), "erro")
        os.remove(self.a.p("raiz/firmware/pacote-3SJ11.json"))
        self.assertEqual(self.estado("firmware"), "erro")

    def test_raiz_informada_ignora_variaveis_de_ambiente(self):
        with mock.patch.dict(os.environ, {"NETAC_FW_DIR": "/nao/existe", "NETAC_PACOTE": "/nao/existe.json",
                                          "NETAC_UPSTREAM": "/nao/existe", "NETAC_UPSTREAM_COMMIT": "b" * 40}):
            r = self.rodar()
        self.assertEqual((r["firmware"]["estado"], r["upstream"]["estado"]), ("ok", "ok"))


class TestUpstream(Base):
    def test_no_commit_e_sem_alteracoes(self):
        r = self.rodar()["upstream"]
        self.assertEqual(r["estado"], "ok")
        self.assertIn(PIN[:12], r["detalhe"])

    def test_nao_baixado(self):
        shutil.rmtree(self.a.up)
        r = self.rodar()["upstream"]
        self.assertEqual(r["estado"], "erro")
        self.assertIn("ainda não foi baixado", r["detalhe"])
        self.assertTrue(r["correcao"].startswith("Use o botão Baixar o projeto de base no aplicativo."))
        self.assertIn(self.a.up, r["correcao"])

    def test_outro_commit(self):
        self.git["rev-parse"] = (0, "c" * 40)
        r = self.rodar()["upstream"]
        self.assertEqual(r["estado"], "erro")
        self.assertIn("cccccccccccc", r["detalhe"])
        self.assertIn(PIN[:12], r["detalhe"])

    def test_alterado(self):
        self.git["diff"] = (1, "")
        r = self.rodar()["upstream"]
        self.assertEqual(r["estado"], "erro")
        self.assertIn("ALTERADOS", r["detalhe"])

    def test_sem_netac_pipeline(self):
        os.remove(os.path.join(self.a.up, "tools/recovery/netac_pipeline.py"))
        self.assertEqual(self.estado("upstream"), "erro")

    def test_sem_git_le_o_head_mas_avisa(self):
        self.git = {"rev-parse": (None, "git não instalado"), "diff": (None, "git não instalado")}
        r = self.rodar()["upstream"]
        self.assertEqual(r["estado"], "aviso")
        self.assertIn("git não instalado", r["detalhe"])
        escreve(os.path.join(self.a.up, ".git/HEAD"), "ref: refs/heads/main\n")
        escreve(os.path.join(self.a.up, ".git/refs/heads/main"), "c" * 40 + "\n")
        self.assertEqual(self.estado("upstream"), "erro")  # commit errado, lido pela ref
        os.remove(os.path.join(self.a.up, ".git/refs/heads/main"))
        self.assertEqual(self.estado("upstream"), "erro")  # nao deu para ler

    def test_git_diff_demorou(self):
        self.git["diff"] = (None, "git demorou demais")
        self.assertEqual(self.estado("upstream"), "aviso")

    def test_pin_vem_do_common_sh(self):
        escreve(self.a.p("raiz/scripts/linux/_common.sh"), 'PIN="${NETAC_UPSTREAM_COMMIT:-%s}"\n' % ("d" * 40))
        self.assertEqual(self.estado("upstream"), "erro")
        self.git["rev-parse"] = (0, "d" * 40)
        self.assertEqual(self.estado("upstream"), "ok")

    def test_pin_padrao_e_o_do_repositorio(self):
        self.assertEqual(D._pin(D.ROOT, False), D.PIN_PADRAO)


@unittest.skipUnless(shutil.which("git"), "precisa do git")
class TestUpstreamComGitDeVerdade(unittest.TestCase):
    def git(self, *args):
        subprocess.run(["git", "-C", self.a.up, "-c", "user.name=t", "-c", "user.email=t@t",
                        "-c", "commit.gpgsign=false"] + list(args),
                       check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def setUp(self):
        self.a = Arvore()
        self.addCleanup(self.a.apaga)
        shutil.rmtree(os.path.join(self.a.up, ".git"))
        self.git("init", "-q")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "x")
        self.head = subprocess.run(["git", "-C", self.a.up, "rev-parse", "HEAD"], check=True,
                                   stdout=subprocess.PIPE).stdout.decode().strip()
        escreve(self.a.p("raiz/scripts/linux/_common.sh"), 'PIN="${NETAC_UPSTREAM_COMMIT:-%s}"\n' % self.head)

    def upstream(self):
        a = self.a
        return [i for i in D.rodar(raiz=a.raiz, sysfs=a.sysfs, dev=a.dev, proc=a.proc, boot=a.boot)
                if i["id"] == "upstream"][0]

    def test_limpo_alterado_e_outro_commit(self):
        self.assertEqual(self.upstream()["estado"], "ok")
        indice = os.stat(os.path.join(self.a.up, ".git/index")).st_mtime_ns
        escreve(os.path.join(self.a.up, "tools/recovery/netac_pipeline.py"), "# mexido\n")
        r = self.upstream()
        self.assertEqual(r["estado"], "erro")
        self.assertIn("ALTERADOS", r["detalhe"])
        self.assertEqual(os.stat(os.path.join(self.a.up, ".git/index")).st_mtime_ns, indice)  # so leitura
        self.git("commit", "-q", "-am", "y")
        self.assertIn("não o revisado " + self.head[:12], self.upstream()["detalhe"])

    def test_git_ausente(self):
        with mock.patch.object(D, "_which", lambda p: None):
            r = self.upstream()
        self.assertEqual(r["estado"], "aviso")
        self.assertIn("git não instalado", r["detalhe"])

    def test_git_que_demora(self):
        with mock.patch.object(D.subprocess, "run", side_effect=subprocess.TimeoutExpired("git", 1)):
            self.assertEqual(D._git(["rev-parse", "HEAD"], self.a.up), (None, "git demorou demais"))


class TestResumoETerminal(Base):
    def test_resumo(self):
        def it(estado, titulo):
            return {"id": "x", "titulo": titulo, "estado": estado, "detalhe": "d", "correcao": None}
        self.assertEqual(D.resumo([it("ok", "A"), it("info", "B")]), "Pronto para recuperar.")
        self.assertEqual(D.resumo([it("ok", "A"), it("aviso", "B")]),
                         "Pronto para recuperar, com 1 aviso para conferir antes: B.")
        self.assertIn("2 avisos", D.resumo([it("aviso", "A"), it("aviso", "B")]))
        self.assertEqual(D.resumo([it("erro", "A"), it("aviso", "B"), it("erro", "C")]),
                         "Ainda não dá para recuperar. Falta resolver: A; C.")
        self.assertEqual(D.resumo([]), "Pronto para recuperar.")
        self.assertIsInstance(D.resumo(None), str)
        self.assertIsInstance(D.resumo([1, "x"]), str)

    def test_relatorio_em_texto(self):
        self.a.ssd(particoes=1)
        self.a.monta("259:11", "/mnt/x", "/dev/nvme1n1p1")
        r = self.rodar()
        txt = D.relatorio(list(r.values()), self.devs())
        for trecho in ("Diagnóstico (somente leitura) - recuperação", "[erro] Uso do SSD pelo sistema",
                       "[ ok ] Versão do sistema", "(kernel %s)" % REL, "[info] Preparo do SSD",
                       "-> Use o botão Preparar o SSD no aplicativo.",
                       "Dispositivo 0000:03:00.0 [1dbe:5636] ROM mode",
                       "nvme1n1p1 (0.00 GB) MONTADO em /mnt/x", "Resumo: Ainda não dá"):
            self.assertIn(trecho, txt)
        self.assertNotIn("\033", txt)
        self.assertIn("\033[1;31m[erro]\033[0m", D.relatorio(list(r.values()), [], cor=True))

    def chama_main(self, argv, itens):
        saida = io.StringIO()
        with mock.patch.object(D, "rodar", lambda: itens), mock.patch.object(D, "dispositivos", lambda: []), \
                contextlib.redirect_stdout(saida):
            codigo = D.main(argv)
        return codigo, saida.getvalue()

    def test_main_texto_e_json(self):
        com_erro = list(self.rodar().values())  # sem SSD
        codigo, txt = self.chama_main([], com_erro)
        self.assertEqual(codigo, 1)
        self.assertIn("Resumo: Ainda não dá", txt)
        codigo, txt = self.chama_main(["--json"], com_erro)
        d = json.loads(txt)
        self.assertEqual((codigo, sorted(d)), (1, ["dispositivos", "itens", "resumo"]))
        self.assertEqual([i["id"] for i in d["itens"]], [i for i, _ in D.ITENS])
        self.a.ssd(driver="vfio-pci")
        self.assertEqual(self.chama_main([], list(self.rodar().values()))[0], 0)

    def test_nesta_maquina_nao_levanta_e_e_rapido(self):
        """Roda de verdade (so leitura) na maquina do teste, seja ela qual for."""
        t = time.monotonic()
        itens, devs = D.rodar(), D.dispositivos()
        self.assertLess(time.monotonic() - t, 2 * D.T_GIT + 2)
        self.assertEqual([i["id"] for i in itens], [i for i, _ in D.ITENS])
        self.assertIsInstance(devs, list)
        self.assertIsInstance(D.resumo(itens), str)
        D.relatorio(itens, devs)


if __name__ == "__main__":
    unittest.main()


class GitSoNoRepositorio(unittest.TestCase):
    def test_instalado_nao_pede_git(self):
        with mock.patch.object(D, "_instalado", return_value=True):
            self.assertNotIn("git", [p for p, _, _ in D._programas()])
        with mock.patch.object(D, "_instalado", return_value=False):
            self.assertIn(("git", "git", True), D._programas())

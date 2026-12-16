"""Testa o fluxo com um controlador falso (sem hardware). Uso: python -m unittest discover tests"""
import contextlib, io, os, sys, types, unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools"))
ROM = ("SSD-5236", "MN-5236")
PROG = ("SSD-DRAM-120216-V", "INNOGRIT")


def mpinfo(fabricante):
    d = bytearray(4096)
    d[0x254:0x25A] = bytes([fabricante, 0xC5, 0x29, 0x49, 0x20, 0])
    return bytes(d)


def rodar(ident, falha=(), mp=mpinfo(0x9B), cc=0, status_identify=0, recovery=0):
    """Roda 'run' e devolve o que foi enviado ao controlador falso."""
    log, atual = [], list(ident)

    def read_mem(*_):
        d = bytearray(4096)
        d[4:4 + len(atual[0])] = atual[0].encode()
        d[24:24 + len(atual[1])] = atual[1].encode()
        return bytes(d)

    class Nvme:
        b = types.SimpleNamespace(rd64=lambda o: 1, rd32=lambda o: cc, dev_addr=lambda o: 0,
                                  zero_mem=lambda *a: None, write_mem=lambda *a: None, read_mem=read_mem)

        def __init__(self, be): pass
        def enable(self, **k): return ("ready", 1, 0)
        def to_recovery(self): return recovery
        def get_mpinfo(self, *a, **k): return mp
        def set_fwconfig(self, p): return 0

        def admin(self, op, **k):
            if op == 0x06 and "verbose" in k:
                return status_identify
            if op == 0x10:
                log.append("COMMIT")
            if op in (0xE4, 0xD0):
                nome = {(0xE4, 3): "ddr", (0xE4, 1): "brandnew", (0xE4, 5): "removecheck"}.get((op, k.get("cdw12")), "smartclean")
                log.append(nome)
                return 2 if nome in falha else 0
            return 0

    def flash_file(nv, p):
        log.append("FLASH " + os.path.basename(p).split("+")[0])
        if "programmer" in p:
            atual[:] = PROG
        return True

    P = types.ModuleType("netac_pipeline")
    P.MAGIC_GRIT = P.MAGIC_INNO = P.BUF_OFF = P.REG_CC = P.REG_CSTS = 0
    P.ASQ_OFF = P.ACQ_OFF = P.SQ0TDBL = 0
    os.environ["NETAC_CDEV"] = "falso"
    P.CDEV, P.VfioCdev, P.Nvme, P.flash_file = "", lambda c: None, Nvme, flash_file
    P.cmfg_conf_page = lambda d: (b"c", None)
    sys.modules["netac_pipeline"] = P
    sys.modules.pop("guided_flash", None)
    import guided_flash as g

    def hold(nv, msg, code=3):
        log.append(f"HOLD{code}")
        raise SystemExit(code)

    relogio = iter(range(0, 10 ** 8, 100))
    with mock.patch.multiple(g, verify=lambda: True, hold=hold, FW_DIR=os.devnull,
                             download_nsid0=lambda *a: log.append("RDISK") or True,
                             gate=lambda t, f: log.append(f), gate_alive=lambda nv, t, f: log.append(f)), \
         mock.patch.object(g, "open", lambda *a: io.BytesIO(b"CMFG"), create=True), \
         mock.patch.object(g.os, "geteuid", lambda: 0, create=True), \
         mock.patch.object(g.time, "sleep", lambda s: None), \
         mock.patch.object(g.time, "time", lambda: next(relogio)), \
         mock.patch.object(g.signal, "signal", lambda *a: None), \
         mock.patch.object(sys, "argv", ["x", "run"]), \
         mock.patch.object(sys, "stderr", sys.stderr), \
         contextlib.redirect_stdout(io.StringIO()):
        try:
            g.main()
        except SystemExit:
            pass
    return log


class Fluxo(unittest.TestCase):
    def test_disco_saudavel_nao_e_tocado(self):
        for ident in (("SSD-DRAM-120216-F", "INNOGRIT"), ("ABC123", "ADATA XPG")):
            self.assertEqual(rodar(ident), [], ident)

    def test_caminho_completo_a_partir_do_rom(self):
        log = rodar(ROM)
        self.assertEqual(log[:3], ["GRAVAR LOADER E PROGRAMMER", "FLASH loader.fw", "FLASH programmer"])
        self.assertIn("APAGAR E GRAVAR RDISK", log)
        self.assertEqual(log[-1], "HOLD0")

    def test_falha_de_fabrica_impede_o_rdisk(self):
        for passo in ("brandnew", "removecheck"):
            log = rodar(PROG, falha=(passo,))
            self.assertNotIn("RDISK", log)
            self.assertEqual(log[-1], "HOLD3")

    def test_falha_na_finalizacao_nao_diz_fim(self):
        self.assertEqual(rodar(PROG, falha=("smartclean",))[-1], "HOLD5")

    def test_nand_errada_ou_sem_resposta_bloqueia(self):
        for mp in (mpinfo(0x2C), None):
            self.assertNotIn("RDISK", rodar(PROG, mp=mp))

    def test_nand_nao_identificada_pede_outra_frase(self):
        self.assertIn("APAGAR SEM CONFIRMAR A NAND", rodar(PROG, mp=bytes(4096)))

    def test_identify_com_erro_depois_do_loader_para(self):
        log = rodar(ROM, cc=1, status_identify=2)
        self.assertNotIn("FLASH programmer", log)
        self.assertEqual(log[-1], "HOLD3")

    def test_torecovery_sem_resposta_nao_grava_nada(self):
        self.assertEqual(rodar(ROM, recovery=None), ["GRAVAR LOADER E PROGRAMMER", "HOLD3"])

    def test_ddr_com_erro_impede_o_rdisk(self):
        log = rodar(PROG, falha=("ddr",))
        self.assertNotIn("RDISK", log)

    def test_eof_e_enter_vazio_nao_abortam_a_etapa_3(self):
        rodar(("ABC", "XYZ"))  # importa o modulo com o controlador falso
        g = sys.modules["guided_flash"]
        linhas = iter(["", "\n", "FRASE\n"])
        nv = types.SimpleNamespace(get_mpinfo=lambda *a, **k: b"x")
        with mock.patch.object(g.select, "select", lambda *a: ([1], [], [])), \
             mock.patch.object(g.sys, "stdin", types.SimpleNamespace(readline=lambda: next(linhas))), \
             mock.patch.object(g.time, "sleep", lambda s: None), \
             contextlib.redirect_stdout(io.StringIO()):
            g.gate_alive(nv, "t", "FRASE")
        self.assertIsNone(next(linhas, None))


if __name__ == "__main__":
    unittest.main()

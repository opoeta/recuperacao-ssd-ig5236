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


SILENCIO = object()  # resposta_destrutiva: ninguem responde (so o keepalive roda)


class UiFalsa:
    """Interface que confirma tudo (ou recusa) e registra o que o fluxo pediu."""

    def __init__(self, log, confirma=True, resposta_destrutiva=None):
        self.log, self.confirma, self.resposta = log, confirma, resposta_destrutiva
        self.etapas, self.pedido = [], None

    def etapa(self, nome): self.etapas.append(nome)
    def confirmar(self, texto, frase): self.log.append(frase); return self.confirma
    def pedir_frase(self, texto, frase): self.log.append(frase); self.pedido = self.resposta or frase
    def segurando(self, msg, codigo): self.log.append(f"HOLD{codigo}"); self.pedido = None

    def ler(self, timeout):
        if self.pedido is SILENCIO:
            return None
        return self.pedido if self.pedido else ""  # em hold, "" = Enter: encerra


class UiQuebrada(UiFalsa):
    """Como a janela caindo: pedir_frase e segurando levantam, e ler levanta nas 2 primeiras vezes.
    Depois ler responde ABORTAR na etapa 3 e Enter no hold."""
    falhas = 2

    def pedir_frase(self, texto, frase):
        self.log.append(frase); self.pedido = "ABORTAR"
        raise BrokenPipeError

    def segurando(self, msg, codigo):
        self.pedido = None
        raise ConnectionResetError

    def ler(self, timeout):
        if self.falhas:
            self.falhas -= 1
            raise BrokenPipeError
        return super().ler(timeout)


def carrega():
    """Importa guided_flash sobre um netac_pipeline falso."""
    P = types.ModuleType("netac_pipeline")
    P.MAGIC_GRIT = P.MAGIC_INNO = P.BUF_OFF = P.REG_CC = P.REG_CSTS = 0
    P.ASQ_OFF = P.ACQ_OFF = P.SQ0TDBL = 0
    P.CDEV, P.VfioCdev = "", lambda c: None
    P.Nvme = type("Nvme", (), {"__init__": lambda self, be: None})
    P.flash_file = P.cmfg_conf_page = None
    sys.modules["netac_pipeline"] = P
    sys.modules.pop("guided_flash", None)
    import guided_flash as g
    return P, g


def rodar(ident, falha=(), mp=mpinfo(0x9B), cc=0, status_identify=0, recovery=0, modo="run",
          explode=None, patches=None, ui_classe=None, conf_st=(0,), conf=b"c", nome=None, **ui):
    """Roda o fluxo e devolve log (o que foi enviado/pedido), codigo de saida e etapas."""
    log, atual = [], list(ident)
    P, g = carrega()

    def read_mem(*_):
        d = bytearray(4096)
        d[4:4 + len(atual[0])] = atual[0].encode()
        d[24:24 + len(atual[1])] = atual[1].encode()
        return bytes(d)

    class Nvme:
        b = types.SimpleNamespace(rd64=lambda o: 1, rd32=lambda o: cc, dev_addr=lambda o: 0,
                                  zero_mem=lambda *a: None, write_mem=lambda *a: None, read_mem=read_mem)
        pendentes = set()

        def enable(self, **k): return ("ready", 1, 0)
        def to_recovery(self): return recovery
        def get_mpinfo(self, *a, **k):  # lista: uma resposta por chamada, a ultima se repete
            return (mp.pop(0) if len(mp) > 1 else mp[0]) if isinstance(mp, list) else mp
        def set_fwconfig(self, p):
            log.append(("CONF", bytes(p)))
            n = sum(1 for x in log if isinstance(x, tuple))
            return conf_st[min(n, len(conf_st)) - 1]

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
        if explode:
            raise explode
        log.append("FLASH " + os.path.basename(p).split("+")[0])
        if "programmer" in p:
            atual[:] = PROG
        return True

    P.flash_file, P.cmfg_conf_page = flash_file, lambda d: (conf, None)
    u = (ui_classe or UiFalsa)(log, **ui)
    relogio = iter(range(0, 10 ** 8, 100))
    with mock.patch.multiple(g, verify=lambda: True, FW_DIR=os.devnull,
                             download_nsid0=lambda *a: log.append("RDISK") or True, **(patches or {})), \
         mock.patch.object(g, "open", lambda *a: io.BytesIO(b"CMFG"), create=True), \
         mock.patch.object(g.time, "sleep", lambda s: None), \
         mock.patch.object(g.time, "time", lambda: next(relogio)), \
         contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        codigo = g.Fluxo(u, abrir=Nvme, nome=nome).executar(modo)
    return types.SimpleNamespace(log=log, codigo=codigo, etapas=u.etapas, g=g)


class Fluxo(unittest.TestCase):
    def test_disco_saudavel_nao_e_tocado(self):
        for ident in (("SSD-DRAM-120216-F", "INNOGRIT"), ("ABC123", "ADATA XPG")):
            r = rodar(ident)
            self.assertEqual((r.log, r.codigo), ([], 4), ident)

    def test_check_nao_grava_nada(self):
        r = rodar(ROM, modo="check")
        self.assertEqual((r.log, r.codigo, r.etapas), ([], 0, ["verificacao", "identificacao"]))

    def test_caminho_completo_a_partir_do_rom(self):
        r = rodar(ROM)
        self.assertEqual(r.log[:3], ["GRAVAR LOADER E PROGRAMMER", "FLASH loader.fw", "FLASH programmer"])
        self.assertIn("APAGAR E GRAVAR RDISK", r.log)
        self.assertEqual((r.log[-1], r.codigo), ("HOLD0", 0))
        self.assertEqual(r.etapas, list(r.g.ETAPAS))

    def test_recusar_a_primeira_confirmacao_nao_grava_nada(self):
        r = rodar(ROM, confirma=False)
        self.assertEqual((r.log, r.codigo), (["GRAVAR LOADER E PROGRAMMER"], 0))

    def test_abortar_na_etapa_3_nao_apaga(self):
        r = rodar(PROG, resposta_destrutiva="ABORTAR")
        self.assertNotIn("brandnew", r.log)
        self.assertEqual((r.log[-1], r.codigo), ("HOLD3", 3))

    def test_falha_de_fabrica_impede_o_rdisk(self):
        for passo in ("brandnew", "removecheck"):
            r = rodar(PROG, falha=(passo,))
            self.assertNotIn("RDISK", r.log)
            self.assertEqual((r.log[-1], r.codigo), ("HOLD3", 3))

    def test_falha_na_finalizacao_nao_diz_fim(self):
        r = rodar(PROG, falha=("smartclean",))
        self.assertEqual((r.log[-1], r.codigo), ("HOLD5", 5))

    def test_nand_errada_ou_sem_resposta_bloqueia(self):
        for mp in (mpinfo(0x2C), None):
            self.assertNotIn("RDISK", rodar(PROG, mp=mp).log)

    def test_nand_nao_identificada_pede_outra_frase(self):
        self.assertIn("APAGAR SEM CONFIRMAR A NAND", rodar(PROG, mp=bytes(4096)).log)

    def test_identify_com_erro_depois_do_loader_para(self):
        r = rodar(ROM, cc=1, status_identify=2)
        self.assertNotIn("FLASH programmer", r.log)
        self.assertEqual(r.log[-1], "HOLD3")

    def test_torecovery_sem_resposta_nao_grava_nada(self):
        self.assertEqual(rodar(ROM, recovery=None).log, ["GRAVAR LOADER E PROGRAMMER", "HOLD3"])

    def test_ddr_com_erro_impede_o_rdisk(self):
        self.assertNotIn("RDISK", rodar(PROG, falha=("ddr",)).log)

    def test_erro_inesperado_depois_de_armado_vira_hold(self):
        r = rodar(ROM, explode=RuntimeError("bug"))
        self.assertEqual((r.log[-1], r.codigo), ("HOLD3", 3))

    def test_erro_inesperado_depois_do_commit_vira_hold(self):
        def quebra(*a, **k): raise RuntimeError("bug")
        r = rodar(PROG, patches={"wait_reset": quebra})
        self.assertEqual(r.log[-2:], ["COMMIT", "HOLD3"])
        self.assertEqual(r.codigo, 3)

    def test_controlador_mudo_no_keepalive_vira_hold(self):
        r = rodar(PROG, mp=[mpinfo(0x9B), mpinfo(0x9B), None], resposta_destrutiva=SILENCIO)
        self.assertNotIn("brandnew", r.log)
        self.assertEqual((r.log[-1], r.codigo), ("HOLD3", 3))

    def test_interface_caindo_nao_derruba_o_processo(self):
        r = rodar(PROG, ui_classe=UiQuebrada)  # nenhuma excecao pode sair daqui
        self.assertNotIn("brandnew", r.log)
        self.assertEqual(r.codigo, 3)

    def test_interface_que_levanta_na_confirmacao_aborta_sem_gravar(self):
        class Ui(UiFalsa):
            def confirmar(self, texto, frase): raise BrokenPipeError
        r = rodar(ROM, ui_classe=Ui)
        self.assertEqual((r.log, r.codigo), ([], 0))

    def test_erro_inesperado_antes_de_gravar_sobe(self):
        _, g = carrega()

        def abrir():
            raise RuntimeError("sem dispositivo")
        with mock.patch.object(g, "verify", lambda: True), contextlib.redirect_stdout(io.StringIO()), \
             self.assertRaises(RuntimeError):
            g.Fluxo(UiFalsa([]), abrir=abrir).executar("run")


class Main(unittest.TestCase):
    def rodar_main(self, argv, euid=0, codigo=7):
        _, g = carrega()
        sinais = {}
        fluxo = mock.Mock(**{"return_value.executar.return_value": codigo})
        with mock.patch.object(sys, "argv", argv), mock.patch.object(g.os, "geteuid", lambda: euid), \
             mock.patch.object(g.signal, "signal", lambda s, h: sinais.__setitem__(s, h)), \
             mock.patch.object(g, "Fluxo", fluxo), \
             mock.patch.object(sys, "stdout", io.StringIO()), mock.patch.object(sys, "stderr", io.StringIO()), \
             self.assertRaises(SystemExit) as e:
            g.main()
        return e.exception.code, fluxo, sinais, g

    def test_main_repassa_o_codigo_e_ignora_sinais(self):
        codigo, fluxo, sinais, g = self.rodar_main(["x", "run"])
        self.assertEqual(codigo, 7)
        fluxo.return_value.executar.assert_called_once_with("run")
        self.assertIsInstance(fluxo.call_args.args[0], g.Terminal)
        for nome in ("SIGINT", "SIGHUP", "SIGTERM"):
            self.assertIs(sinais[getattr(g.signal, nome)], g.signal.SIG_IGN)

    def test_main_recusa_modo_errado_e_sem_root(self):
        for argv, euid in ((["x", "apagar"], 0), (["x", "run"], 1000)):
            codigo, fluxo, _, _ = self.rodar_main(argv, euid)
            self.assertEqual(codigo, 1)
            fluxo.assert_not_called()


class Terminal(unittest.TestCase):
    def setUp(self):
        _, self.g = carrega()

    def test_eof_e_enter_vazio_nao_abortam_a_etapa_3(self):
        g = self.g
        linhas = iter(["", "\n", "FRASE\n"])
        mpinfos = []
        f = g.Fluxo(g.Terminal())
        f.nv = types.SimpleNamespace(get_mpinfo=lambda *a, **k: mpinfos.append(1) or b"x")
        with mock.patch.object(g.select, "select", lambda *a: ([1], [], [])), \
             mock.patch.object(g.sys, "stdin", types.SimpleNamespace(readline=lambda: next(linhas))), \
             mock.patch.object(g.time, "sleep", lambda s: None), \
             contextlib.redirect_stdout(io.StringIO()):
            f.gate_alive("t", "FRASE")
        self.assertIsNone(next(linhas, None))
        self.assertEqual(len(mpinfos), 2)  # o keepalive rodou depois do EOF e do Enter vazio

    def test_terminal_com_erro_de_leitura_conta_como_eof(self):
        def eio(*a): raise OSError(5, "EIO")
        with mock.patch.object(self.g.select, "select", eio), mock.patch.object(self.g.time, "sleep", lambda s: None):
            self.assertIsNone(self.g.Terminal().ler(3))

    def test_eof_na_primeira_confirmacao_aborta(self):
        def eof(*a): raise EOFError
        with mock.patch("builtins.input", eof), contextlib.redirect_stdout(io.StringIO()):
            self.assertFalse(self.g.Terminal().confirmar("t", "FRASE"))

    def test_enter_encerra_o_hold_e_eof_nao(self):
        g = self.g
        linhas = iter(["", "\n"])
        f = g.Fluxo(g.Terminal())
        f.nv = types.SimpleNamespace(b=types.SimpleNamespace(rd64=lambda o: 1, rd32=lambda o: 0))
        with mock.patch.object(g.select, "select", lambda *a: ([1], [], [])), \
             mock.patch.object(g.sys, "stdin", types.SimpleNamespace(readline=lambda: next(linhas))), \
             mock.patch.object(g.time, "sleep", lambda s: None), \
             contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(g.Encerra) as e:
                f.hold("msg", 7)
        self.assertEqual(e.exception.codigo, 7)
        self.assertIsNone(next(linhas, None))


if __name__ == "__main__":
    unittest.main()


class NomeNoConf(unittest.TestCase):
    def setUp(self):
        self.P, self.g = carrega()
        self.conf = bytearray(4096)
        self.conf[:4] = b"CONF"

    def test_conf_com_nome(self):
        import oem
        with contextlib.redirect_stdout(io.StringIO()):
            novo = self.g.conf_com_nome(bytes(self.conf), ("Netac NV7000", "23073WJE40000001"))
            self.assertEqual(oem.campos(novo), ("Netac NV7000", "23073WJE40000001"))
            self.assertEqual(novo[:4], b"CONF")
            self.assertIsNone(self.g.conf_com_nome(bytes(self.conf), None))
            cheio = oem.aplica(self.conf, "OUTRO", "X1")
            self.assertIsNone(self.g.conf_com_nome(bytes(cheio), ("Netac NV7000", "1")))

    def run_com_nome(self, conf_st):
        import oem
        mp = bytearray(mpinfo(0x9B))
        mp[:4] = b"INMW"
        mp[0x1C:0x1C + 4] = b"SN01"
        mp[0x30:0x30 + 5] = b"Netac"
        r = rodar(ROM, mp=bytes(mp), conf_st=conf_st, conf=bytes(self.conf), nome=("Netac", "SN01"))
        return r, [p for x in r.log if isinstance(x, tuple) for p in [x[1]]], oem

    def test_run_manda_o_conf_com_o_nome(self):
        r, enviados, oem = self.run_com_nome((0,))
        self.assertEqual(r.codigo, 0)
        self.assertEqual(len(enviados), 1)
        self.assertEqual(oem.campos(enviados[0]), ("Netac", "SN01"))
        self.assertIn("COMMIT", r.log)

    def test_conf_com_nome_recusado_volta_ao_original(self):
        r, enviados, oem = self.run_com_nome((2, 0))
        self.assertEqual(r.codigo, 0)
        self.assertEqual([oem.campos(p) for p in enviados], [("Netac", "SN01"), ("", "")])
        self.assertEqual(enviados[1], bytes(self.conf))

    def test_os_dois_conf_recusados_param_antes_do_commit(self):
        r, enviados, _ = self.run_com_nome((2, 2))
        self.assertEqual(len(enviados), 2)
        self.assertNotIn("COMMIT", r.log)  # (o flash_file falso nao faz commit): o do rdisk nao foi enviado
        self.assertNotEqual(r.codigo, 0)


class NomeEscolhidoNoRun(unittest.TestCase):
    def test_sem_nome_escolhido_vai_o_conf_original(self):
        mp = bytearray(mpinfo(0x9B))
        mp[:4] = b"INMW"
        mp[0x30:0x30 + 5] = b"Netac"
        mp[0x1C:0x1C + 4] = b"SN01"
        conf = bytearray(4096)
        conf[:4] = b"CONF"
        r = rodar(ROM, mp=bytes(mp), conf=bytes(conf))
        self.assertEqual(r.codigo, 0)
        self.assertEqual([x[1] for x in r.log if isinstance(x, tuple)], [bytes(conf)])

    def test_nome_escolhido_vai_no_conf(self):
        import oem
        mp = bytearray(mpinfo(0x9B))
        mp[:4] = b"INMW"
        mp[0x1C:0x1C + 4] = b"SN01"
        mp[0x30:0x30 + 5] = b"Netac"
        conf = bytearray(4096)
        conf[:4] = b"CONF"
        r = rodar(ROM, mp=bytes(mp), conf=bytes(conf), nome=("Meu SSD", "X1"))
        self.assertEqual(r.codigo, 0)
        enviados = [x[1] for x in r.log if isinstance(x, tuple)]
        self.assertEqual([oem.campos(p) for p in enviados], [("Meu SSD", "X1")])

    def test_nome_invalido_nem_comeca(self):
        P, g = carrega()
        with self.assertRaises(ValueError):
            g.Fluxo(UiFalsa([]), nome=("Netác", "1"))

"""Roda o Fluxo REAL de guided_flash (com o netac_pipeline REAL do vendor/) por cima do simulador
tools/simulador.py, com o tempo acelerado. Sem o vendor/ baixado, estes testes sao pulados.
Funciona em qualquer ordem com os outros testes: restaura sys.modules, sys.path e o ambiente."""
import contextlib, importlib.util, io, os, sys, tempfile, time, unittest
from unittest import mock

RAIZ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOOLS = os.path.join(RAIZ, "tools")
PIPELINE = os.path.join(RAIZ, "vendor", "netac-nv7000-recovery", "tools", "recovery", "netac_pipeline.py")
FATOR = 0.005  # 1 s simulado = 5 ms reais
MODULOS = ("netac_pipeline", "guided_flash", "simulador")


class UiFalsa:
    """Confirma tudo. 'resposta' responde a etapa 3 (None = a frase pedida); 'atraso' = segundos
    (simulados) sem resposta nenhuma antes de responder, com o keepalive rodando."""

    def __init__(self, resposta=None, atraso=0):
        self.resposta, self.atraso = resposta, atraso
        self.log, self.etapas, self.pedido, self.t_pedido = [], [], None, 0

    def etapa(self, nome): self.etapas.append(nome)
    def confirmar(self, texto, frase): self.log.append(frase); return True

    def pedir_frase(self, texto, frase):
        self.log.append(frase)
        self.pedido, self.t_pedido = self.resposta or frase, time.time()

    def segurando(self, msg, codigo): self.log.append(f"HOLD{codigo}"); self.pedido = None

    def ler(self, timeout):
        if self.pedido is None:
            return ""  # em hold: Enter encerra
        if time.time() < self.t_pedido + self.atraso:
            time.sleep(timeout)
            return None
        return self.pedido


@unittest.skipUnless(os.path.isfile(PIPELINE), "vendor/netac-nv7000-recovery ausente (rode scripts/linux/01)")
class Simulador(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        antes = {m: sys.modules.get(m) for m in MODULOS}

        def restaura_modulos():
            for m, v in antes.items():
                if v is None:
                    sys.modules.pop(m, None)
                else:
                    sys.modules[m] = v
        cls.addClassCleanup(restaura_modulos)
        caminho = list(sys.path)
        cls.addClassCleanup(lambda: sys.path.__setitem__(slice(None), caminho))
        ambiente = mock.patch.dict(os.environ)
        ambiente.start()
        cls.addClassCleanup(ambiente.stop)
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.pasta = tmp.name

        sys.path.insert(0, TOOLS)
        for m in MODULOS:
            sys.modules.pop(m, None)
        spec = importlib.util.spec_from_file_location("netac_pipeline", PIPELINE)
        P = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(P)
        sys.modules["netac_pipeline"] = P
        import simulador as S
        os.environ["NETAC_FW_DIR"] = cls.pasta
        os.environ["NETAC_PACOTE"] = S.preparar_firmware(cls.pasta)
        import guided_flash as g
        cls.P, cls.S, cls.g = P, S, g

    def rodar(self, cenario, ui=None, modo="run"):
        ui = ui or UiFalsa()
        abertos, saida = [], io.StringIO()

        def abrir():
            abertos.append(self.S.abrir_simulado(cenario, FATOR))
            self.addCleanup(abertos[-1].b.parar)
            return abertos[-1]
        with self.S.acelerar(FATOR), contextlib.redirect_stdout(saida), contextlib.redirect_stderr(saida):
            codigo = self.g.Fluxo(ui, abrir=abrir).executar(modo)
        sim = abertos[-1].b
        sim.parar()  # congela o estado: nada muda depois que o fluxo terminou
        return codigo, sim, ui, saida.getvalue()

    @staticmethod
    def nomes(sim, personalidade=None):
        return [c["nome"] for c in sim.recebidos if personalidade in (None, c["personalidade"])]

    def test_caminho_completo_a_partir_do_rom(self):
        codigo, sim, ui, log = self.rodar("ok")
        self.assertEqual(codigo, 0, log)
        self.assertEqual(sim.personalidade, "recuperado")
        self.assertEqual(sim.violacoes, [], log)
        self.assertEqual(ui.etapas, list(self.g.ETAPAS))
        self.assertEqual(ui.log[-1], "HOLD0")
        self.assertIn("APAGAR E GRAVAR RDISK", ui.log)
        for nome in ("ToRecovery", "DDR", "mpinfo", "BrandNew", "RemoveCheck", "SetFWconfig", "SmartClean"):
            self.assertIn(nome, self.nomes(sim))
        self.assertTrue(all(c["status"] in (0, None) for c in sim.recebidos), sim.recebidos)
        # o nome de fabrica lido do mpinfo vai junto no CONF; o resto da pagina e a do rdisk
        sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools"))
        import oem
        # sem nome escolhido, vai o CONF do rdisk como veio (o texto do mpinfo nao e o nome de fabrica)
        self.assertTrue(oem.vazios(sim.conf_enviado), log)
        self.assertIn("CONF: sem nome escolhido", log)

    def test_programmer_parado(self):
        codigo, sim, ui, log = self.rodar("programmer")
        self.assertEqual(codigo, 0, log)
        self.assertEqual((sim.personalidade, sim.violacoes), ("recuperado", []), log)
        self.assertNotIn("loader", ui.etapas)
        self.assertNotIn("ToRecovery", self.nomes(sim))

    def test_disco_saudavel_e_recusado_sem_gravar(self):
        codigo, sim, ui, log = self.rodar("saudavel")
        self.assertEqual(codigo, 4, log)
        self.assertEqual(self.nomes(sim), ["Identify"])
        self.assertEqual(sim.personalidade, "saudavel")

    def test_cenarios_de_falha_terminam_em_hold_sem_violacao(self):
        casos = {  # cenario: (codigo, rdisk foi gravado?)
            "loader_mudo": (3, False), "cid_errado": (3, False), "nand_micron": (3, False),
            "falha_removecheck": (3, False), "falha_smartclean": (5, True),
        }
        for cenario, (esperado, gravou) in casos.items():
            with self.subTest(cenario):
                codigo, sim, ui, log = self.rodar(cenario)
                self.assertEqual((codigo, ui.log[-1]), (esperado, f"HOLD{esperado}"), log)
                self.assertEqual(sim.violacoes, [], log)
                self.assertEqual("Commit" in self.nomes(sim, "programmer"), gravou)
                self.assertEqual("Download" in self.nomes(sim, "programmer"), gravou)

    def test_mpinfo_vazio_pede_a_outra_frase(self):
        codigo, sim, ui, log = self.rodar("mpinfo_vazio", UiFalsa(resposta="ABORTAR"))
        self.assertIn("APAGAR SEM CONFIRMAR A NAND", ui.log)
        self.assertEqual((codigo, sim.violacoes), (3, []), log)
        self.assertNotIn("BrandNew", self.nomes(sim))

    def test_interface_lenta_na_confirmacao_nao_derruba_o_controlador(self):
        codigo, sim, ui, log = self.rodar("programmer", UiFalsa(atraso=60))
        self.assertEqual((codigo, sim.violacoes, sim.personalidade), (0, [], "recuperado"), log)
        self.assertGreaterEqual(self.nomes(sim).count("mpinfo"), 15)  # keepalive a cada 3 s

    def test_cc_en_zero_com_o_loader_subindo_e_violacao(self):
        g = self.g
        with self.S.acelerar(FATOR), contextlib.redirect_stdout(io.StringIO()):
            nv = self.S.abrir_simulado("ok", FATOR)
            self.addCleanup(nv.b.parar)
            self.assertEqual(nv.enable(timeout=5)[0], "ready")
            self.assertEqual(nv.to_recovery(), 0)
            self.assertTrue(self.P.flash_file(nv, g.path(g.LOADER)))
            self.assertEqual(nv.b.subindo, "loader")
            nv.enable(timeout=5)  # o que guided_flash nunca faz depois de um commit
        self.assertEqual(nv.b.personalidade, "rom")
        self.assertEqual(len(nv.b.violacoes), 1)
        self.assertIn("CC.EN=0", nv.b.violacoes[0])

    def test_programmer_parado_sem_comando_trava(self):
        S_PISO = max(20, self.S.PISO_OCIOSO_REAL / FATOR)
        with self.S.acelerar(FATOR), contextlib.redirect_stdout(io.StringIO()):
            nv = self.S.abrir_simulado("programmer", FATOR)
            self.addCleanup(nv.b.parar)
            nv.enable(timeout=5)
            self.assertIsNotNone(nv.get_mpinfo(0, verbose=False))
            time.sleep(2 * S_PISO)  # passa do limite e do piso de tempo real
            self.assertIsNone(nv.admin(0xF2, cdw14=self.P.MAGIC_GRIT, cdw15=self.P.MAGIC_INNO,
                                       prp1=nv.b.dev_addr(self.P.BUF_OFF), timeout=5, verbose=False))
        self.assertTrue(nv.b.travado)
        self.assertIn("sem comando", nv.b.violacoes[0])

    def test_comando_fora_da_personalidade_e_recusado(self):
        with self.S.acelerar(FATOR), contextlib.redirect_stdout(io.StringIO()):
            nv = self.S.abrir_simulado("ok", FATOR)
            self.addCleanup(nv.b.parar)
            nv.enable(timeout=5)
            st = nv.admin(0xE4, cdw12=3, cdw14=self.P.MAGIC_GRIT, cdw15=self.P.MAGIC_INNO, timeout=5)
        self.assertEqual(st, self.S.ST_OPCODE_INVALIDO)

    def test_cenarios_listados(self):
        self.assertEqual(set(self.S.CENARIOS), {"ok", "programmer", "saudavel", "loader_mudo", "nand_micron",
                                                "mpinfo_vazio", "falha_removecheck", "falha_smartclean",
                                                "cid_errado"})
        with self.assertRaises(ValueError):
            self.S.preparar_firmware(os.path.join(RAIZ, "firmware", "x"))


if __name__ == "__main__":
    unittest.main()

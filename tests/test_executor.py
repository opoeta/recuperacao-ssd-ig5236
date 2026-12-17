"""Testa o executor (socket, protocolo, pedidos) sem hardware e sem root."""
import json, os, shutil, socket, sys, tempfile, threading, time, unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools"))
import executor as E


class Conexao:
    """Cliente minimo do protocolo, para os testes."""

    def __init__(self, caminho, desde=0, ola=True):
        self.s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.s.settimeout(5)
        self.s.connect(caminho)
        self.f = self.s.makefile("rb")
        if ola:
            self.manda({"tipo": "ola", "versao": 1, "desde": desde})

    def manda(self, msg):
        self.s.sendall((json.dumps(msg) + "\n").encode())

    def le(self):
        linha = self.f.readline()
        return json.loads(linha) if linha else None

    def ate(self, cond):
        while True:
            m = self.le()
            if m is None or cond(m):
                return m

    def fecha(self):
        self.f.close()
        self.s.close()


class Base(unittest.TestCase):
    def setUp(self):
        self.pasta = tempfile.mkdtemp(prefix="ig5236-teste-")
        self.registro = E.Registro()
        self.ui = E.UiSocket(self.registro)
        self.servidor = self.novo_servidor()

    def novo_servidor(self, uid=None, iniciar=True):
        s = E.Servidor(os.path.join(self.pasta, "sock"), os.getuid() if uid is None else uid,
                       self.registro, self.ui, {"pid": 1, "modo": "run", "simulacao": "teste"})
        if iniciar:
            s.iniciar()
        return s

    def tearDown(self):
        self.servidor.fechar()
        try:
            os.close(self.servidor.trava)
        except (AttributeError, OSError):
            pass
        shutil.rmtree(self.pasta, ignore_errors=True)

    def em_thread(self, f, *a):
        r = {}
        t = threading.Thread(target=lambda: r.setdefault("v", f(*a)), daemon=True)
        t.start()
        return t, r


class Protocolo(Base):
    def test_ola_e_reconexao_sem_buraco_nem_repeticao(self):
        for i in range(3):
            self.registro.publicar({"tipo": "log", "texto": f"a{i}"})
        c = Conexao(self.servidor.caminho)
        ola = c.le()
        self.assertEqual((ola["tipo"], ola["simulacao"], ola["versao"]), ("ola", "teste", 1))
        vistos = [c.le()["texto"] for _ in range(3)]
        self.assertEqual(vistos, ["a0", "a1", "a2"])
        c.fecha()
        for i in range(3, 6):
            self.registro.publicar({"tipo": "log", "texto": f"a{i}"})
        c = Conexao(self.servidor.caminho, desde=2)
        c.le()  # ola
        self.assertEqual([c.le()["texto"] for _ in range(4)], ["a2", "a3", "a4", "a5"])
        self.registro.publicar({"tipo": "log", "texto": "novo"})
        self.assertEqual(c.le()["texto"], "novo")
        c.fecha()

    def test_lixo_no_socket_nao_derruba_o_executor(self):
        c = Conexao(self.servidor.caminho, ola=False)
        c.s.sendall(b"nao e json\n[1,2]\n{\"tipo\": \"ola\", \"desde\": \"x\"}\n")
        self.assertEqual(c.le()["tipo"], "ola")
        c.fecha()
        c = Conexao(self.servidor.caminho, ola=False)
        c.s.sendall(b"x" * (E.MAX_LINHA + 10))  # linha gigante: o cliente cai, o executor nao
        c.fecha()
        c = Conexao(self.servidor.caminho)
        self.assertEqual(c.le()["tipo"], "ola")
        c.fecha()

    def test_cliente_lento_nao_trava_o_fluxo(self):
        c = Conexao(self.servidor.caminho)  # conecta e nunca le
        time.sleep(0.2)
        t0 = time.monotonic()
        for i in range(E.FILA_CLIENTE + 5000):
            self.registro.publicar({"tipo": "log", "texto": "x" * 200})
        self.assertLess(time.monotonic() - t0, 10)
        time.sleep(0.2)
        self.assertEqual(self.registro.clientes, set())  # foi desconectado
        c.fecha()

    def test_segundo_executor_e_recusado(self):
        outro = self.novo_servidor(iniciar=False)
        with self.assertRaisesRegex(RuntimeError, "ja existe um executor"):
            outro.iniciar()

    def test_pasta_e_socket_so_do_dono(self):
        self.assertEqual(os.stat(self.servidor.pasta).st_mode & 0o777, 0o700)
        self.assertEqual(os.stat(self.servidor.caminho).st_mode & 0o777, 0o600)

    @unittest.skipIf(os.geteuid() == 0, "como root, toda conexao e aceita")
    def test_outro_usuario_e_recusado(self):
        self.servidor.fechar()
        os.close(self.servidor.trava)
        self.servidor = self.novo_servidor(uid=os.getuid() + 1)
        c = Conexao(self.servidor.caminho)
        try:
            recebido = c.le()
        except ConnectionResetError:  # fechou com o "ola" ainda nao lido
            recebido = None
        self.assertIsNone(recebido)   # conexao fechada sem nenhuma mensagem
        c.fecha()


class Pedidos(Base):
    def conecta(self):
        c = Conexao(self.servidor.caminho)
        c.le()
        return c

    def test_confirmar_confere_a_frase_no_executor(self):
        c = self.conecta()
        for resposta, esperado in (("quase a frase", False), ("  FRASE  ", True)):
            t, r = self.em_thread(self.ui.confirmar, "texto", "FRASE")
            p = c.ate(lambda m: m["tipo"] == "pedido")
            self.assertEqual((p["modo"], p["frase"]), ("confirmar", "FRASE"))
            c.manda({"tipo": "resposta", "id": p["id"], "texto": resposta})
            t.join(5)
            self.assertIs(r["v"], esperado)
            self.assertEqual(c.ate(lambda m: m["tipo"] == "pedido_fechado")["id"], p["id"])
        c.fecha()

    def test_resposta_a_pedido_antigo_e_ignorada(self):
        c = self.conecta()
        self.ui.pedir_frase("etapa 3", "FRASE")
        antigo = c.ate(lambda m: m["tipo"] == "pedido")["id"]
        self.ui.segurando("hold", 3)
        novo = c.ate(lambda m: m["tipo"] == "pedido")["id"]
        c.manda({"tipo": "resposta", "id": antigo, "texto": ""})  # um Enter atrasado
        self.assertIsNone(self.ui.ler(0.3))                       # nao encerra o hold
        c.manda({"tipo": "resposta", "id": novo, "texto": ""})
        self.assertEqual(self.ui.ler(2), "")
        c.fecha()

    def test_resposta_que_chegou_antes_da_pergunta_nao_vale(self):
        self.ui.pedir_frase("etapa 3", "FRASE")
        pid = self.ui.n
        self.ui.receber(pid + 1, "")   # resposta "do futuro", antes do hold existir
        self.ui.segurando("hold", 3)
        self.assertIsNone(self.ui.ler(0.2))

    def test_enter_vazio_mantem_o_pedido_destrutivo_aberto(self):
        self.ui.pedir_frase("etapa 3", "FRASE")
        pid = self.ui.n
        self.ui.receber(pid, "")
        self.assertEqual(self.ui.ler(1), "")
        self.ui.receber(pid, "FRASE")
        self.assertEqual(self.ui.ler(1), "FRASE")
        self.ui.receber(pid, "ABORTAR")   # depois da frase o pedido fechou
        self.assertIsNone(self.ui.ler(0.2))

    def test_ler_respeita_o_timeout(self):
        self.ui.pedir_frase("etapa 3", "FRASE")
        t0 = time.monotonic()
        self.assertIsNone(self.ui.ler(0.3))
        self.assertLess(abs(time.monotonic() - t0 - 0.3), 0.2)

    def test_resposta_fica_no_registro(self):
        self.ui.segurando("hold", 5)
        self.ui.receber(self.ui.n, "liberar")
        self.ui.ler(1)
        tipos = [e["tipo"] for e in self.registro.eventos]
        self.assertEqual(tipos, ["pedido", "resposta", "pedido_fechado"])


class Robustez(Base):
    """Achados da revisao: um cliente do mesmo uid nao pode travar nem inchar o executor."""

    def test_texto_invalido_nao_derruba_quem_esta_conectado(self):
        c = Conexao(self.servidor.caminho)
        c.le()
        self.ui.segurando("hold", 3)
        pid = c.ate(lambda m: m["tipo"] == "pedido")["id"]
        c.s.sendall(b'{"tipo": "resposta", "id": %d, "texto": "\\ud800x"}\n' % pid)
        self.assertIsNotNone(self.ui.ler(2))
        self.ui.segurando("hold 2", 3)
        self.assertEqual(c.ate(lambda m: m["tipo"] == "pedido")["texto"], "hold 2")  # ainda recebe
        c.fecha()

    def test_enter_vazio_e_id_errado_nao_crescem_nada(self):
        self.ui.pedir_frase("etapa 3", "FRASE")
        pid = self.ui.n
        antes = len(self.registro.eventos)
        for _ in range(500):
            self.ui.receber(pid, "")
            self.ui.receber(pid + 7, "lixo")
            self.ui.receber(True, "x")
            self.ui.ler(0.001)
        self.assertEqual(len(self.registro.eventos), antes)
        self.assertLessEqual(self.ui.respostas.qsize(), 16)

    def test_tchau_antes_do_fim_nao_vale(self):
        c = Conexao(self.servidor.caminho)
        c.le()
        c.manda({"tipo": "tchau"})
        time.sleep(0.2)
        self.assertFalse(self.servidor.tchau.is_set())
        self.servidor.terminou.set()
        c.manda({"tipo": "tchau"})
        self.assertTrue(self.servidor.tchau.wait(2))
        c.fecha()

    def test_replay_maior_que_a_fila_sincroniza(self):
        for i in range(E.FILA_CLIENTE + 500):
            self.registro.publicar({"tipo": "log", "texto": str(i)})
        c = Conexao(self.servidor.caminho)
        c.s.settimeout(20)
        self.assertEqual(c.le()["tipo"], "ola")
        ultimo = c.ate(lambda m: m.get("seq") == E.FILA_CLIENTE + 500)
        self.assertIsNotNone(ultimo)
        c.fecha()

    def test_conexoes_demais_nao_param_o_aceite(self):
        extras = []
        for _ in range(E.MAX_CLIENTES + 4):  # mudas: nunca mandam o "ola"
            extras.append(Conexao(self.servidor.caminho, ola=False))
            time.sleep(0.02)  # nao enche o backlog do listen (isso e o kernel, nao o executor)
        for x in extras:
            x.fecha()
        time.sleep(0.3)
        c = Conexao(self.servidor.caminho)
        self.assertEqual(c.le()["tipo"], "ola")
        c.fecha()

    def test_log_nao_segue_symlink_nem_reaproveita_arquivo(self):
        alvo = os.path.join(self.pasta, "alvo")
        open(alvo, "w").close()
        logs = os.path.join(self.pasta, "logs")
        os.makedirs(logs)
        nome = time.strftime("executor-run-%Y%m%d-%H%M%S")
        for seg in range(3):  # cobre a virada de segundo
            n = time.strftime("executor-run-%Y%m%d-%H%M%S", time.localtime(time.time() + seg))
            os.symlink(alvo, os.path.join(logs, n + ".log"))
        caminho, f = E.abre_log(logs, "executor-run", os.getuid())
        f.write("x")
        f.close()
        self.assertFalse(os.path.islink(caminho))
        self.assertEqual(os.path.getsize(alvo), 0)


class SaidaELog(unittest.TestCase):
    def test_linhas_impressas_viram_eventos_e_vao_para_o_arquivo(self):
        with tempfile.TemporaryFile("w+") as f:
            r = E.Registro(f)
            s = E.SaidaRegistro(r)
            s.write("um\ndo")
            s.write("is\ntres\n")
            r.publicar({"tipo": "pedido", "id": 1, "modo": "hold", "texto": "FIM", "frase": None, "codigo": 0})
            self.assertEqual([e.get("texto") for e in r.eventos[:3]], ["um", "dois", "tres"])
            f.seek(0)
            texto = f.read()
        self.assertIn("dois", texto)
        self.assertIn("[pedido 1 hold] FIM", texto)


RAIZ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TEM_VENDOR = os.path.isfile(os.path.join(RAIZ, "vendor", "netac-nv7000-recovery", "tools", "recovery", "netac_pipeline.py"))


@unittest.skipUnless(TEM_VENDOR, "vendor/netac-nv7000-recovery ausente")
class PontaAPontaSimulado(unittest.TestCase):
    """Lanca o executor de verdade (processo separado) com o simulador e o conduz pelo protocolo."""

    def roda(self, cenario, respostas, reconectar=False):
        import subprocess
        pasta = tempfile.mkdtemp(prefix="ig5236-e2e-")
        self.addCleanup(shutil.rmtree, pasta, True)
        p = subprocess.Popen([sys.executable, "-B", os.path.join(RAIZ, "tools", "executor.py"), "--modo", "run",
                              "--simular", cenario, "--escala", "0.01", "--pasta", os.path.join(pasta, "s"),
                              "--logs", pasta, "--espera-fim", "10"],
                             stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, start_new_session=True)
        self.addCleanup(lambda: p.poll() is None and p.kill())
        caminho = os.path.join(pasta, "s", "executor.sock")
        for _ in range(100):
            if os.path.exists(caminho):
                break
            time.sleep(0.05)
        c, eventos, ultimo = Conexao(caminho), [], 0
        self.assertTrue(c.le()["simulacao"])
        while True:
            m = c.le()
            self.assertIsNotNone(m, "o executor fechou a conexao antes do fim")
            eventos.append(m)
            ultimo = m["seq"]
            if m["tipo"] == "pedido":
                if reconectar:  # a janela cai bem no pedido e volta
                    reconectar = False
                    c.fecha()
                    c = Conexao(caminho, desde=ultimo)
                    c.le()
                c.manda({"tipo": "resposta", "id": m["id"], "texto": respostas.get(m["modo"], "")})
            if m["tipo"] == "fim":
                c.manda({"tipo": "tchau"})
                break
        c.fecha()
        self.assertEqual(p.wait(15), m["codigo"])
        seqs = [e["seq"] for e in eventos]
        self.assertEqual(seqs, sorted(set(seqs)))  # sem buraco de ordem nem repeticao
        logs = [n for n in os.listdir(pasta) if n.startswith("executor-run-sim")]
        self.assertEqual(len(logs), 1)
        return m["codigo"], eventos

    def test_recuperacao_simulada_completa_com_reconexao(self):
        codigo, eventos = self.roda("ok", {"confirmar": "GRAVAR LOADER E PROGRAMMER",
                                           "frase": "APAGAR E GRAVAR RDISK"}, reconectar=True)
        self.assertEqual(codigo, 0)
        etapas = [e["nome"] for e in eventos if e["tipo"] == "etapa"]
        self.assertEqual(etapas[-1], "finalizacao")
        self.assertTrue(any("FIM. AGORA" in e.get("texto", "") for e in eventos if e["tipo"] == "pedido"))

    def test_recusa_na_confirmacao_nao_grava(self):
        codigo, eventos = self.roda("ok", {"confirmar": "nao"})
        self.assertEqual(codigo, 0)
        etapas = [e["nome"] for e in eventos if e["tipo"] == "etapa"]
        self.assertEqual(etapas, ["verificacao", "identificacao", "loader"])  # parou na confirmacao
        logs = " ".join(e["texto"] for e in eventos if e["tipo"] == "log")
        self.assertNotIn("ToRecovery", logs)
        self.assertNotIn("== flash", logs)

    def test_disco_saudavel_e_recusado(self):
        codigo, _ = self.roda("saudavel", {})
        self.assertEqual(codigo, 4)


if __name__ == "__main__":
    unittest.main()

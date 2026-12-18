"""Testa a logica da janela (tools/janela_modelo.py) sem GTK, sem hardware e sem root."""
import ast, contextlib, io, json, os, queue, shutil, sys, tempfile, threading, time, unittest

RAIZ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(RAIZ, "tools"))
import executor as E
import janela_modelo as J

OLA = {"tipo": "ola", "versao": 1, "pid": 10, "modo": "run", "simulacao": "ok", "escala": 0.05, "seq": 0}


def ev(seq, tipo, **campos):
    return dict(campos, tipo=tipo, seq=seq, t=1700000000.0 + seq)


def pedido(seq, pid, modo, frase=None, codigo=None, texto="texto do pedido"):
    return ev(seq, "pedido", id=pid, modo=modo, texto=texto, frase=frase, codigo=codigo)


def conectado(**ola):
    m = J.Modelo()
    m.aplicar(dict(OLA, **ola))
    return m


class Eventos(unittest.TestCase):
    def test_antes_do_ola_nada_vale(self):
        m = J.Modelo()
        self.assertEqual(m.aplicar(ev(1, "log", texto="x")), [])
        self.assertEqual((m.ultimo, m.linhas, m.em_andamento()), (0, [], False))

    def test_ola_log_e_repeticao_na_reconexao(self):
        m = J.Modelo()
        self.assertEqual(m.aplicar(OLA)[0][0], "ola")
        self.assertEqual((m.modo, m.simulacao, m.pid), ("run", "ok", 10))
        self.assertIn("SIMULAÇÃO", m.texto_simulacao())
        self.assertEqual(m.aplicar(ev(1, "log", texto="a"))[0][0], "linhas")
        self.assertEqual(m.aplicar(ev(2, "log", texto="FALHOU x")), [("linhas", [(m.linhas[-1][0], "erro")])])
        self.assertEqual(m.aplicar(ev(2, "log", texto="FALHOU x")), [])  # repetido
        self.assertEqual(m.aplicar(ev(1, "log", texto="a")), [])
        self.assertEqual((m.ultimo, len(m.linhas)), (2, 2))
        self.assertEqual(m.msg_ola(), {"tipo": "ola", "versao": 1, "desde": 2})
        # reconexao com o mesmo executor: nada e zerado
        self.assertEqual(m.aplicar(dict(OLA, seq=2))[0][0], "ola")
        self.assertEqual((m.ultimo, len(m.linhas)), (2, 2))

    def test_executor_real_nao_tem_faixa(self):
        m = conectado(simulacao=None)
        self.assertIsNone(m.simulacao)
        self.assertEqual(m.texto_simulacao(), "")

    def test_lixo_nao_derruba(self):
        m = conectado()
        for lixo in (None, [], "x", {}, {"tipo": "log"}, {"tipo": "log", "seq": "1", "texto": "a"},
                     {"tipo": "log", "seq": True, "texto": "a"}, ev(1, "inventado"), ev(2, "log"),
                     ev(3, "etapa"), ev(4, "fim"), ev(5, "pedido", id="x", modo="frase"),
                     ev(6, "pedido", id=1, modo="outro")):
            m.aplicar(lixo)
        self.assertIsNone(m.pedido)
        self.assertIsNone(m.codigo)

    def test_outro_executor_zera_e_pede_reconexao(self):
        m = conectado()
        m.aplicar(ev(1, "etapa", nome="verificacao"))
        m.aplicar(pedido(2, 1, "hold", codigo=3))
        efeitos = m.aplicar(dict(OLA, pid=11))
        self.assertEqual(efeitos[0][0], "reiniciar")
        self.assertEqual((m.ultimo, m.pedido, m.etapa, m.linhas, m.ola), (0, None, None, [], None))
        # sobras da conexao antiga (pedidas com o "desde" velho) nao entram
        self.assertEqual(m.aplicar(ev(3, "log", texto="velho")), [])
        self.assertEqual(m.aplicar(dict(OLA, pid=11))[0][0], "ola")
        self.assertEqual(m.aplicar(ev(1, "log", texto="novo"))[0][0], "linhas")
        self.assertEqual((m.pid, m.ultimo), (11, 1))

    def test_mesmo_pid_com_menos_eventos_tambem_e_outro_executor(self):
        m = conectado()
        for i in range(1, 6):
            m.aplicar(ev(i, "log", texto="a"))
        self.assertEqual(m.aplicar(dict(OLA, seq=2))[0][0], "reiniciar")

    def test_versao_diferente_so_mostra(self):
        m = conectado(versao=2)
        self.assertTrue(m.incompativel)
        m.aplicar(pedido(1, 1, "hold", codigo=3))
        self.assertEqual(m.acoes(), ())
        self.assertIsNone(m.resposta("encerrar"))


class Etapas(unittest.TestCase):
    def test_lista_igual_a_do_fluxo(self):
        with open(os.path.join(RAIZ, "tools", "guided_flash.py"), encoding="utf-8") as f:
            arvore = ast.parse(f.read())
        etapas = next(ast.literal_eval(n.value) for n in arvore.body
                      if isinstance(n, ast.Assign) and getattr(n.targets[0], "id", "") == "ETAPAS")
        self.assertEqual(J.NOMES_ETAPAS, tuple(etapas))

    def estados(self, m):
        return {n: e for n, _, e in m.estado_etapas()}

    def test_atual_feitas_e_puladas(self):
        m = conectado()
        self.assertEqual(set(self.estados(m).values()), {"pendente"})
        for i, nome in enumerate(("verificacao", "identificacao", "ddr_mpinfo"), 1):
            m.aplicar(ev(i, "etapa", nome=nome))
        e = self.estados(m)
        self.assertEqual((e["verificacao"], e["identificacao"], e["loader"], e["programmer"], e["ddr_mpinfo"],
                          e["destrutiva"]), ("feita", "feita", "pulada", "pulada", "atual", "pendente"))

    def test_hold_com_erro_marca_problema_e_fim_ok_marca_feita(self):
        m = conectado()
        m.aplicar(ev(1, "etapa", nome="loader"))
        m.aplicar(pedido(2, 1, "hold", codigo=3))
        self.assertEqual(self.estados(m)["loader"], "problema")
        m = conectado()
        m.aplicar(ev(1, "etapa", nome="finalizacao"))
        m.aplicar(pedido(2, 1, "hold", codigo=0, texto="FIM. AGORA: desligue o PC"))
        self.assertTrue(m.fim_gravacao)
        self.assertEqual(self.estados(m)["finalizacao"], "feita")
        m.aplicar(ev(3, "pedido_fechado", id=1))
        m.aplicar(ev(4, "fim", codigo=0))
        self.assertEqual(self.estados(m)["finalizacao"], "feita")
        m = conectado()
        m.aplicar(ev(1, "etapa", nome="identificacao"))
        m.aplicar(ev(2, "fim", codigo=4))
        self.assertEqual(self.estados(m)["identificacao"], "problema")

    def test_confirmacao_recusada_marca_abortada(self):
        m = conectado()
        m.aplicar(ev(1, "etapa", nome="loader"))
        m.aplicar(pedido(2, 1, "confirmar", "GRAVAR"))
        m.aplicar(ev(3, "resposta", id=1, texto="ABORTAR"))
        self.assertEqual(self.estados(m)["loader"], "abortada")
        m.aplicar(ev(4, "pedido_fechado", id=1))
        m.aplicar(ev(5, "fim", codigo=0))
        # codigo 0, mas a pessoa desistiu: nao e "recuperacao concluida"
        self.assertEqual(m.desfecho(), "desistiu")
        self.assertFalse(m.fim_gravacao)
        self.assertEqual(self.estados(m)["loader"], "abortada")
        fracao, titulo, texto = J.progresso(m)
        self.assertIn("desistiu", titulo)
        self.assertIn("nada foi gravado", titulo)
        self.assertNotIn("Pós-recuperação", titulo + texto)

    def test_desfechos(self):
        def fim(codigo, modo="run", linhas=(), hold_final=False, **ola):
            m = conectado(modo=modo, **ola)
            n = 0
            for n, texto in enumerate(linhas, 1):
                m.aplicar(ev(n, "log", texto=texto))
            if hold_final:
                m.aplicar(pedido(n + 1, 1, "hold", codigo=0, texto="FIM. AGORA: desligue o PC e corte a energia"))
                m.aplicar(ev(n + 2, "pedido_fechado", id=1))
            m.aplicar(ev(n + 3, "fim", codigo=codigo))
            return m.desfecho()

        self.assertIsNone(conectado().desfecho())
        self.assertEqual(fim(0, hold_final=True), "concluida")
        self.assertEqual(fim(0), "desistiu")
        self.assertEqual(fim(5), "parcial")
        self.assertEqual(fim(3), "falhou")
        self.assertEqual(fim(4), "falhou")
        rom = ["[inicio] SN='SSD-5236' MN='MN-5236' FR='2.0.0.3'", "Modo check: nada foi gravado. ROM mode: True"]
        prog = ["[inicio] SN='SSD-DRAM-120216-V' MN='INNOGRIT' FR='3.S.J.11'", "Modo check: nada foi gravado. ROM mode: False"]
        bom = ["[inicio] SN='SSD-DRAM-120216-F' MN='INNOGRIT' FR='3.S.J.11'", "Modo check: nada foi gravado. ROM mode: False"]
        self.assertEqual(fim(0, "check", rom), "check_rom")
        self.assertEqual(fim(0, "check", prog), "check_programmer")
        self.assertEqual(fim(0, "check", bom), "check_saudavel")
        self.assertEqual(fim(0, "check", []), "check_saudavel")
        self.assertEqual(fim(3, "check", rom), "falhou")
        # o caso real visto num SSD 1dbe:5236 que nunca fica pronto
        travado = ["estado inicial: CAP=0x00000030a2030fff VS=0x00010400 CC=0x00000000 CSTS=0x00000000",
                   "[inicio] enable -> timeout CSTS=0x00000000 em 30.0s", "sem identidade no inicio. Nada foi gravado."]
        self.assertEqual(fim(3, "check", travado), "check_travado")
        self.assertEqual(fim(3, "run", travado), "falhou")
        self.assertIn("ROM mode", J.DESFECHOS["check_travado"][1])
        # um hold com codigo 0 num check, ou sem o texto do fim, nao e "gravacao concluida"
        m = conectado(modo="check")
        m.aplicar(pedido(1, 1, "hold", codigo=0, texto="FIM. AGORA: x"))
        self.assertFalse(m.fim_gravacao)
        m = conectado()
        m.aplicar(pedido(1, 1, "hold", codigo=3, texto="FALHOU; FIM. AGORA nao"))
        self.assertFalse(m.fim_gravacao)
        self.assertEqual(set(J.DESFECHOS), {"concluida", "desistiu", "parcial", "falhou", "check_rom",
                                            "check_programmer", "check_saudavel", "check_travado"})


class Pedidos(unittest.TestCase):
    def test_sem_pedido_nada_sai(self):
        m = conectado()
        self.assertEqual(m.acoes(), ())
        for acao in ("continuar", "abortar", "encerrar", "matar"):
            self.assertIsNone(m.resposta(acao, "qualquer"))
        self.assertFalse(m.frase_confere(""))

    def test_confirmar_so_com_a_frase_exata(self):
        m = conectado()
        m.aplicar(pedido(1, 7, "confirmar", "GRAVAR LOADER E PROGRAMMER"))
        self.assertEqual(m.acoes(), ("continuar", "abortar"))
        for errado in ("", "gravar loader e programmer", "GRAVAR LOADER E PROGRAMME", "GRAVAR  LOADER E PROGRAMMER",
                       "GRAVAR LOADER E PROGRAMMER!", None):
            self.assertFalse(m.frase_confere(errado), errado)
            self.assertIsNone(m.resposta("continuar", errado))
        self.assertTrue(m.frase_confere(" GRAVAR LOADER E PROGRAMMER "))
        self.assertEqual(m.resposta("continuar", "GRAVAR LOADER E PROGRAMMER"),
                         {"tipo": "resposta", "id": 7, "texto": "GRAVAR LOADER E PROGRAMMER"})
        self.assertEqual(m.resposta("abortar"), {"tipo": "resposta", "id": 7, "texto": "ABORTAR"})
        self.assertIsNone(m.resposta("encerrar"))

    def test_frase_destrutiva_so_manda_a_frase_ou_abortar(self):
        m = conectado()
        m.aplicar(pedido(1, 2, "frase", "APAGAR E GRAVAR RDISK"))
        enviados = [m.resposta("continuar", t) for t in ("", "APAGAR", "apagar e gravar rdisk", "ABORTAR", "x")]
        self.assertEqual(enviados, [None] * 5)  # erro de digitacao nunca vira aborto, nem Enter vazio
        self.assertEqual(m.resposta("continuar", "APAGAR E GRAVAR RDISK")["texto"], "APAGAR E GRAVAR RDISK")
        self.assertEqual(m.resposta("abortar", "APAGAR E GRAVAR RDISK")["texto"], "ABORTAR")
        self.assertIsNone(m.resposta("encerrar"))

    def test_hold_so_aceita_encerrar(self):
        m = conectado()
        m.aplicar(pedido(1, 3, "hold", codigo=3))
        self.assertEqual(m.acoes(), ("encerrar",))
        self.assertIsNone(m.resposta("continuar", ""))
        self.assertIsNone(m.resposta("abortar"))
        self.assertEqual(m.resposta("encerrar"), {"tipo": "resposta", "id": 3, "texto": ""})

    def test_decisao_antiga_nao_responde_pedido_novo(self):
        m = conectado()
        m.aplicar(pedido(1, 1, "frase", "APAGAR E GRAVAR RDISK"))
        m.aplicar(ev(2, "pedido_fechado", id=1))
        m.aplicar(pedido(3, 2, "hold", codigo=3))
        # a confirmacao de "Abortar" (pedido 1) ficou aberta enquanto o pedido virou o hold 2
        self.assertIsNone(m.resposta("abortar", id_pedido=1))
        self.assertIsNone(m.resposta("encerrar", id_pedido=1))
        self.assertEqual(m.resposta("encerrar", id_pedido=2)["id"], 2)

    def test_dialogo_antigo_nao_responde_a_outro_executor(self):
        m = conectado()
        m.aplicar(pedido(1, 1, "hold", codigo=3))
        chave = m.chave_pedido()
        self.assertEqual(chave, (10, 1))
        self.assertEqual(m.resposta("encerrar", chave=chave)["id"], 1)
        # outro executor, e o pedido dele tambem tem id 1
        m.aplicar(dict(OLA, pid=11))
        m.aplicar(dict(OLA, pid=11))
        m.aplicar(pedido(1, 1, "hold", codigo=3))
        self.assertIsNone(m.resposta("encerrar", chave=chave))
        self.assertEqual(m.resposta("encerrar", chave=m.chave_pedido())["id"], 1)
        self.assertIsNone(J.Modelo().chave_pedido())

    def test_depois_de_enviar_nao_envia_de_novo_ate_cair(self):
        m = conectado()
        m.aplicar(pedido(1, 1, "hold", codigo=0))
        msg = m.resposta("encerrar")
        m.marcar_enviada(msg)
        self.assertEqual(m.acoes(), ())
        self.assertIsNone(m.resposta("encerrar"))
        m.conexao_caiu()  # nao sabemos se chegou: pode reenviar (o executor ignora se ja fechou)
        self.assertEqual(m.resposta("encerrar"), msg)

    def test_pedido_fechado_e_fim(self):
        m = conectado()
        m.aplicar(pedido(1, 1, "confirmar", "X"))
        self.assertEqual(m.aplicar(ev(2, "pedido_fechado", id=9)), [("pedido_fechado", 9)])
        self.assertIsNotNone(m.pedido)  # fechamento de outro pedido nao fecha o atual
        m.aplicar(ev(3, "pedido_fechado", id=1))
        self.assertIsNone(m.pedido)
        m.aplicar(pedido(4, 2, "hold", codigo=5))
        self.assertTrue(m.em_andamento())
        self.assertEqual(m.aplicar(ev(5, "fim", codigo=5))[-1], ("fim", 5))
        self.assertEqual((m.pedido, m.codigo, m.terminou, m.em_andamento()), (None, 5, True, False))
        self.assertIn("rdisk gravado", m.linhas[-1][0])
        self.assertEqual(m.msg_tchau(), {"tipo": "tchau"})

    def test_pedido_entra_no_registro_com_a_frase(self):
        m = conectado()
        m.aplicar(pedido(1, 1, "frase", "APAGAR E GRAVAR RDISK", texto="ETAPA 3\nATENCAO: sem volta"))
        textos = [t for t, _ in m.linhas]
        self.assertTrue(any("ETAPA 3" in t for t in textos))
        self.assertTrue(any("frase: APAGAR E GRAVAR RDISK" in t for t in textos))
        self.assertEqual(len(textos), 3)


class Auxiliares(unittest.TestCase):
    def setUp(self):
        self.pasta = tempfile.mkdtemp(prefix="ig5236-janela-")
        self.addCleanup(shutil.rmtree, self.pasta, ignore_errors=True)

    def arquivo(self, nome, texto, mtime=None):
        caminho = os.path.join(self.pasta, nome)
        with open(caminho, "w", encoding="utf-8") as f:
            f.write(texto)
        if mtime:
            os.utime(caminho, (mtime, mtime))
        return caminho

    def test_classifica_e_filtra(self):
        self.assertEqual([J.classifica(t) for t in ("FALHOU o commit", "ERRO inesperado", "ATENCAO: x",
                                                    "  [hold] CAP=0x1", "Processo em HOLD", "tudo certo")],
                         ["erro", "erro", "atencao", "hold", "hold", ""])
        linhas = [("abc Loader", ""), ("outra", "erro"), ("LOADER fim", "")]
        self.assertEqual(J.filtra(linhas, " loader "), [linhas[0], linhas[2]])
        self.assertEqual(J.filtra(linhas, ""), linhas)
        self.assertEqual(J.filtra(linhas, "nada"), [])

    def test_cenarios_tolerante(self):
        self.assertEqual(J.cenarios(os.path.join(self.pasta, "nao-existe.py")), list(J.CENARIOS_PADRAO))
        self.assertEqual(J.cenarios(self.arquivo("quebrado.py", "CENARIOS = {")), list(J.CENARIOS_PADRAO))
        self.assertEqual(J.cenarios(self.arquivo("dinamico.py", "CENARIOS = dict(a=f())")), list(J.CENARIOS_PADRAO))
        self.assertEqual(J.cenarios(self.arquivo("vazio.py", "CENARIOS = {}")), list(J.CENARIOS_PADRAO))
        bom = self.arquivo("bom.py", "import nao_existe\nCENARIOS = {'ok': 'tudo certo', 'ruim': 'falha'}\n")
        self.assertEqual(J.cenarios(bom), [("ok", "tudo certo"), ("ruim", "falha")])
        self.assertEqual(J.cenarios(self.arquivo("lista.py", "CENARIOS = ['a', ('b', 'desc')]")),
                         [("a", ""), ("b", "desc")])
        self.assertIn("ok", [n for n, _ in J.cenarios()])
        self.assertEqual([n for n, _ in J.CENARIOS_PADRAO],
                         ["ok", "programmer", "saudavel", "loader_mudo", "nand_micron", "mpinfo_vazio",
                          "falha_removecheck", "falha_smartclean", "cid_errado"])

    def test_logs_listados_e_lidos(self):
        self.arquivo(".gitkeep", "")
        self.arquivo("run-1.log", "a\n", mtime=1000)
        novo = self.arquivo("executor-run-sim-2.log", "10:00:00 ok\n10:00:01 FALHOU x\n", mtime=2000)
        os.mkdir(os.path.join(self.pasta, "pasta"))
        os.symlink(novo, os.path.join(self.pasta, "atalho.log"))
        logs = J.listar_logs(self.pasta)
        self.assertEqual([(a["nome"], a["executor"]) for a in logs],
                         [("executor-run-sim-2.log", True), ("run-1.log", False)])
        self.assertEqual(J.ler_log(novo), [("10:00:00 ok", ""), ("10:00:01 FALHOU x", "erro")])
        self.assertEqual(J.listar_logs(os.path.join(self.pasta, "nao-existe")), [])
        # sem pasta: junta as pastas de registros (a do root e a da pessoa); so nelas um registro e seguido
        from unittest import mock
        outra = tempfile.mkdtemp(prefix="ig5236-logs-")
        self.addCleanup(shutil.rmtree, outra, ignore_errors=True)
        with open(os.path.join(outra, "f3-20260101-000000.log"), "w") as f:
            f.write("ETAPA formatando\n")
        with mock.patch.object(J, "_pastas_de_logs", lambda: [outra, self.pasta, os.path.join(outra, "nao-existe")]):
            nomes = [a["nome"] for a in J.listar_logs()]
            self.assertEqual(len(nomes), len(logs) + 1)
            self.assertIn("f3-20260101-000000.log", nomes)
            self.assertEqual(J.log_permitido(os.path.join(outra, "f3-20260101-000000.log")),
                             os.path.realpath(os.path.join(outra, "f3-20260101-000000.log")))
            for fora in ("/etc/passwd", os.path.join(outra, "sub", "x.log"), os.path.join(outra, "..", "x.log"), "", None):
                self.assertIsNone(J.log_permitido(fora), fora)
        with mock.patch.object(J, "_pastas_de_logs", lambda: 1 / 0):
            self.assertEqual(J.pastas_de_logs(), [J.LOGS])
        grande = self.arquivo("grande.log", "".join(f"linha {i}\n" for i in range(1000)))
        fim = J.ler_log(grande, limite=100)
        self.assertEqual((fim[0][1], fim[-1][0]), ("atencao", "linha 999"))
        self.assertLess(len(fim), 20)
        with open(os.path.join(self.pasta, "binario.log"), "wb") as f:
            f.write(b"\xff\xfe ok\n")
        self.assertEqual(len(J.ler_log(os.path.join(self.pasta, "binario.log"))), 1)

    def test_comando_de_simulacao(self):
        cmd = J.comando_simulacao("run", "ok", 0.05, python="py")
        self.assertEqual(cmd[:3] + cmd[3:], ["py", "-B", "-I", os.path.join(RAIZ, "tools", "executor.py"),
                                             "--modo", "run", "--simular", "ok", "--escala", "0.05"])
        self.assertEqual(J.comando_simulacao("check", "ok", 1, pasta="/p", logs="/l", espera_fim=3, python="py")[10:],
                         ["--pasta", "/p", "--logs", "/l", "--espera-fim", "3"])
        for modo, cenario, escala in (("real", "ok", 0.05), ("run", "", 0.05), ("run", None, 0.05),
                                      ("run", "--uid", 0.05), ("run", "ok", 0), ("run", "ok", 5), ("run", "ok", "x")):
            with self.assertRaises(ValueError):
                J.comando_simulacao(modo, cenario, escala)

    def test_nada_de_comando_ou_script_nos_textos(self):
        """Quem usa o aplicativo nunca ve nome de script, comando ou terminal."""
        proibido = ("scripts/", ".sh", "sudo", "terminal", "cliente.py", "modprobe", "lspci", "apt ", "apt-get",
                    "docs/", "guided_flash", "systemctl", "comando")
        for nome in ("janela.py", "janela_modelo.py"):
            with open(os.path.join(RAIZ, "tools", nome), encoding="utf-8") as f:
                arvore = ast.parse(f.read())
            docs = set()
            for no in ast.walk(arvore):
                if isinstance(no, (ast.Module, ast.ClassDef, ast.FunctionDef)) and ast.get_docstring(no, clean=False):
                    docs.add(id(no.body[0].value))
            for no in ast.walk(arvore):
                if isinstance(no, ast.Constant) and isinstance(no.value, str) and id(no) not in docs:
                    texto = no.value.casefold()
                    if nome == "janela_modelo.py" and (texto.endswith(".py") or "--" in texto or len(texto) < 12
                                                       or "terminal=false" in texto
                                                       or texto.startswith("/usr/bin/")):
                        continue  # nomes de arquivo, opcoes e a linha do .desktop: nao sao mostrados
                    for p in proibido:
                        self.assertNotIn(p, texto, f"{nome}:{no.lineno}: {no.value!r}")

    def test_diagnostico_normalizado(self):
        itens = J.normaliza_itens([{"id": "a", "titulo": "A", "estado": "ok", "detalhe": "d", "correcao": None},
                                   {"id": "b", "estado": "inventado"}, "lixo", None])
        self.assertEqual(itens, [{"id": "a", "titulo": "A", "estado": "ok", "detalhe": "d", "correcao": ""},
                                 {"id": "b", "titulo": "b", "estado": "info", "detalhe": "", "correcao": ""}])
        self.assertEqual(J.normaliza_itens(None), [])
        titulo, sub = J.descreve_dispositivo({"endereco": "0000:01:00.0", "id": "1dbe:5636", "rom_mode": True,
                                              "driver": "nvme", "montado": True, "nvme": None})
        self.assertEqual(titulo, "0000:01:00.0 1dbe:5636 (ROM mode)")
        self.assertIn("driver: nvme", sub)
        self.assertIn("MONTADA", sub)
        self.assertEqual(J.descreve_dispositivo("x"), ("x", ""))

    def test_codigos(self):
        self.assertIn("ROM mode", J.significado_codigo(4))
        self.assertIn("desconhecido", J.significado_codigo(99))
        self.assertEqual(J.tamanho_legivel(10), "10 B")
        self.assertEqual(J.tamanho_legivel(2048), "2.0 KiB")


class AcoesRoot(unittest.TestCase):
    """Montagem dos comandos do pkexec e leitura do resultado. Nenhum teste roda o pkexec."""
    DEV = "0000:01:00.0"
    BASE = ["pkexec", "/usr/bin/python3", "-B", "-I", os.path.join(RAIZ, "tools", "acoes_root.py")]
    USUARIO = ["/usr/bin/python3", "-B", "-I", os.path.join(RAIZ, "tools", "acoes_usuario.py")]

    def test_comandos(self):
        self.assertEqual(J.comando_root("iommufd"), self.BASE + ["iommufd"])
        self.assertEqual(J.comando_root("preparar", dev=self.DEV), self.BASE + ["preparar", "--dev", self.DEV])
        self.assertEqual(J.comando_root("preparar", dev=self.DEV, aceitar_id=True),
                         self.BASE + ["preparar", "--dev", self.DEV, "--aceitar-id"])
        self.assertEqual(J.comando_root("desfazer", dev=self.DEV), self.BASE + ["desfazer", "--dev", self.DEV])
        self.assertEqual(J.comando_root("executor", dev=self.DEV, modo="check", uid=1000),
                         self.BASE + ["executor", "--modo", "check", "--dev", self.DEV, "--uid", "1000"])
        self.assertEqual(J.comando_root("executor", dev=self.DEV, modo="run", uid=1000)[6:8], ["--modo", "run"])
        self.assertEqual(J.comando_root("estado"), self.BASE[1:] + ["estado"])  # sem root, sem pkexec
        self.assertEqual(J.comando_root("dependencias"), self.BASE + ["dependencias"])
        self.assertEqual(J.comando_root("dependencias", multiverse=True), self.BASE + ["dependencias", "--multiverse"])
        self.assertEqual(J.comando_root("apst"), self.BASE + ["apst"])
        self.assertEqual(J.comando_root("smart", dev=self.DEV), self.BASE + ["smart", "--dev", self.DEV])
        self.assertEqual(J.comando_root("f3", dev=self.DEV, modo="rapido", confirmar="nvme1n1", uid=1000),
                         self.BASE + ["f3", "--dev", self.DEV, "--modo", "rapido", "--confirmar", "nvme1n1",
                                      "--uid", "1000"])

    def test_instalado_o_alvo_do_pkexec_e_o_programa_do_pacote(self):
        ajudante = "/usr/lib/ig5236/ig5236-root"
        kw = dict(instalado=True, helper=ajudante)
        self.assertEqual(J.comando_root("iommufd", **kw), ["pkexec", ajudante, "iommufd"])
        self.assertEqual(J.comando_root("estado", **kw), [ajudante, "estado"])  # sem root, sem pkexec
        self.assertEqual(J.comando_root("executor", dev=self.DEV, modo="run", uid=1000, **kw),
                         ["pkexec", ajudante, "executor", "--modo", "run", "--dev", self.DEV, "--uid", "1000"])
        self.assertEqual(J.comando_root("f3", dev=self.DEV, modo="rapido", confirmar="nvme1n1", uid=1000, **kw)[:3],
                         ["pkexec", ajudante, "f3"])
        self.assertNotIn("python", " ".join(J.comando_root("preparar", dev=self.DEV, **kw)))
        self.assertEqual(J.comando_root("iommufd", instalado=False), self.BASE + ["iommufd"])
        with self.assertRaises(ValueError):  # as recusas valem igual
            J.comando_root("executor", dev=self.DEV, modo="run", uid=0, **kw)
        self.assertIn("5 minutos", J.texto_senha(True, instalado=True))
        self.assertNotIn("5 minutos", J.texto_senha(True, instalado=False))
        self.assertIn("5 minutos", J.texto_do_que_vem(instalado=True))
        self.assertIn("duas vezes", J.texto_do_que_vem(instalado=False))
        self.assertNotIn("duas vezes", J.texto_do_que_vem(instalado=True))

    def test_instalar_no_sistema(self):
        base = ["/usr/bin/python3", "-B", "-I", os.path.join(RAIZ, "tools", "empacotar.py")]
        self.assertEqual(J.comando_empacotar(), base)
        self.assertEqual(J.comando_empacotar(sem_firmware=True), base + ["--sem-firmware"])
        if os.path.isfile(base[-1]):  # o empacotar.py de verdade entende a opcao
            with open(base[-1], encoding="utf-8") as f:
                self.assertIn('"--sem-firmware"', f.read())
        with tempfile.TemporaryDirectory() as pasta:
            deb = os.path.join(pasta, "ig5236-recuperacao_1.0_all.deb")
            with self.assertRaises(ValueError):  # ainda nao existe
                J.comando_instalar_pacote(deb)
            open(deb, "w").close()
            self.assertEqual(J.comando_instalar_pacote(deb),
                             ["pkexec", "/usr/bin/apt-get", "install", "-y", "--reinstall", deb])
            outro = os.path.join(pasta, "x.txt")
            open(outro, "w").close()
            for ruim in (None, "", "pacote.deb", "-o=x.deb", outro, pasta + "/../" + os.path.basename(pasta) + "/" +
                         os.path.basename(deb), deb + "\n", "curl"):
                with self.assertRaises(ValueError, msg=ruim):
                    J.comando_instalar_pacote(ruim)
        r = {"ok": False, "cancelado": False, "tempo_esgotado": False, "log": [],
             "mensagem": "Nao consegui gerar o pacote: O firmware em firmware/ nao esta completo"}
        self.assertTrue(J.falta_firmware_no_pacote(r))
        self.assertFalse(J.falta_firmware_no_pacote(dict(r, mensagem="O upstream nao foi baixado")))
        self.assertFalse(J.falta_firmware_no_pacote(dict(r, ok=True)))
        self.assertFalse(J.falta_firmware_no_pacote(dict(r, cancelado=True)))
        self.assertIn("só para este computador", J.TEXTO_INSTALAR)
        # programa do sistema (sem JSON no fim): vale o codigo de saida
        r = J.rodar_acao([sys.executable, "-c", 'print("Configurando...")'], sem_json=True)
        self.assertEqual((r["ok"], r["log"]), (True, ["Configurando..."]))
        r = J.rodar_acao([sys.executable, "-c", 'import sys; print("E: quebrado"); sys.exit(100)'], sem_json=True)
        self.assertEqual((r["ok"], r["cancelado"]), (False, False))
        self.assertIn("E: quebrado", r["mensagem"])
        self.assertTrue(J.rodar_acao([sys.executable, "-c", "import sys; sys.exit(126)"], sem_json=True)["cancelado"])

    def test_comandos_sem_root(self):
        for acao in ("baixar-upstream", "baixar-firmware", "verificar-firmware", "relatorio-pos"):
            self.assertEqual(J.comando_usuario(acao), self.USUARIO + [acao])
        self.assertEqual(J.comando_usuario("importar-firmware", rar="/home/x/Downloads/netac.rar"),
                         self.USUARIO + ["importar-firmware", "--rar", "/home/x/Downloads/netac.rar"])
        # um nome estranho vai como UM argumento, sem shell: nao ha o que escapar
        self.assertEqual(J.comando_usuario("importar-firmware", rar="/tmp/a b; rm -rf ~.rar")[-1], "/tmp/a b; rm -rf ~.rar")
        for kw in (dict(acao="shell"), dict(acao="importar-firmware"), dict(acao="importar-firmware", rar="relativo.rar"),
                   dict(acao="importar-firmware", rar="--rar"), dict(acao="importar-firmware", rar="/a\nb.rar"),
                   dict(acao="importar-firmware", rar=None), dict(acao="baixar-upstream", rar="/x.rar"),
                   dict(acao="iommufd")):
            with self.assertRaises(ValueError, msg=kw):
                J.comando_usuario(**kw)
        self.assertNotIn("pkexec", J.comando_usuario("baixar-firmware"))

    def test_recusas(self):
        ruins = [dict(acao="shell"), dict(acao="preparar"), dict(acao="preparar", dev="01:00.0"),
                 dict(acao="preparar", dev="0000:01:00.0; rm -rf /"), dict(acao="preparar", dev="0000:01:00.8"),
                 dict(acao="preparar", dev="0000:0G:00.0"), dict(acao="preparar", dev="--aceitar-id"),
                 dict(acao="preparar", dev=None), dict(acao="desfazer", dev=self.DEV, aceitar_id=True),
                 dict(acao="executor", dev=self.DEV), dict(acao="executor", dev=self.DEV, modo="apagar", uid=1000),
                 dict(acao="executor", dev=self.DEV, modo="run", uid=0),
                 dict(acao="executor", dev=self.DEV, modo="run", uid="1000"),
                 dict(acao="executor", dev="x", modo="run", uid=1000),
                 dict(acao="iommufd", multiverse=True), dict(acao="dependencias", aceitar_id=True),
                 dict(acao="smart"), dict(acao="smart", dev="nvme0n1"), dict(acao="apst", confirmar="nvme0n1"),
                 dict(acao="f3", dev=self.DEV, modo="rapido"), dict(acao="f3", dev=self.DEV, modo="rapido", confirmar="sda"),
                 dict(acao="f3", dev=self.DEV, modo="rapido", confirmar="nvme0n1p1"),
                 dict(acao="f3", dev=self.DEV, modo="tudo", confirmar="nvme0n1"),
                 dict(acao="f3", dev=self.DEV, modo="rapido", confirmar="nvme0n1", uid=0),
                 dict(acao="f3-trabalho", dev=self.DEV, modo="rapido", confirmar="nvme0n1")]
        for kw in ruins:
            with self.assertRaises(ValueError, msg=kw):
                J.comando_root(**kw)
        self.assertTrue(J.dev_valido("0000:0a:1f.7"))
        for ruim in ("0000:0A:1f.7", "0000:01:00.0 ", "", None, 5, "0000-01:00.0"):
            self.assertFalse(J.dev_valido(ruim), ruim)

    def test_o_acoes_root_entende_cada_comando(self):
        """Passa o argv montado aqui pelo analisador de verdade do acoes_root.py, com as acoes
        trocadas por um registro (nada roda de fato e nada precisa de root)."""
        if not os.path.isfile(os.path.join(RAIZ, "tools", "acoes_root.py")):
            self.skipTest("tools/acoes_root.py ausente")
        import acoes_root
        from unittest import mock
        chamadas = []

        class Falso:
            def __getattr__(self, nome):
                return lambda *a: chamadas.append((nome, a)) or {"mensagem": "feito"}

        casos = [
            (dict(acao="iommufd"), ("iommufd", ())),
            (dict(acao="dependencias", multiverse=True), ("dependencias", (True,))),
            (dict(acao="preparar", dev=self.DEV, aceitar_id=True), ("preparar", (self.DEV, True))),
            (dict(acao="desfazer", dev=self.DEV), ("desfazer", (self.DEV,))),
            (dict(acao="executor", dev=self.DEV, modo="check", uid=1000),
             ("executor", ("check", self.DEV, 1000, None, None))),
            (dict(acao="executor", dev=self.DEV, modo="run", uid=1000, nome=("Netac NV7000", "SN-1")),
             ("executor", ("run", self.DEV, 1000, "Netac NV7000", "SN-1"))),
            (dict(acao="nome", dev=self.DEV), ("nome", (self.DEV, False, None, None))),
            (dict(acao="nome", dev=self.DEV, nome=("Meu SSD", "X1")), ("nome", (self.DEV, False, "Meu SSD", "X1"))),
            (dict(acao="smart", dev=self.DEV), ("smart", (self.DEV,))),
            (dict(acao="apst"), ("apst", ())),
            (dict(acao="f3", dev=self.DEV, modo="completo", confirmar="nvme1n1", uid=1000),
             ("f3", (self.DEV, "completo", "nvme1n1", 1000))),
            (dict(acao="estado"), ("estado", ())),
        ]
        ajudante = "/usr/lib/ig5236/ig5236-root"
        for kw, esperado in [(k, e) for k, e in casos] + [(dict(k, instalado=True, helper=ajudante), e) for k, e in casos]:
            cmd = J.comando_root(**kw)
            alvo = ajudante if kw.get("instalado") else os.path.join(RAIZ, "tools", "acoes_root.py")
            argv = cmd[cmd.index(alvo) + 1:]
            saida = io.StringIO()
            with mock.patch.object(acoes_root.os, "geteuid", return_value=0), contextlib.redirect_stdout(saida):
                codigo = acoes_root.main(argv, acoes=Falso())
            self.assertEqual((codigo, chamadas[-1]), (0, esperado), kw)
            r = J.ler_saida_root(saida.getvalue(), codigo)
            self.assertEqual((r["ok"], r["mensagem"]), (True, "feito"), kw)

    def test_o_acoes_usuario_entende_cada_comando(self):
        caminho = os.path.join(RAIZ, "tools", "acoes_usuario.py")
        if not os.path.isfile(caminho):
            self.skipTest("tools/acoes_usuario.py ausente")
        with open(caminho, encoding="utf-8") as f:
            fonte = f.read()
        for acao in J.ACOES_USUARIO:
            self.assertIn(f'"{acao}"', fonte)
        self.assertIn('"--rar"', fonte)

    def test_leitura_da_saida(self):
        r = J.ler_saida_root('modprobe ok\n\n{"ok": true, "mensagem": "/dev/iommu presente.", "x": 1}\n', 0)
        self.assertEqual((r["ok"], r["cancelado"], r["mensagem"], r["log"], r["dados"]["x"]),
                         (True, False, "/dev/iommu presente.", ["modprobe ok"], 1))
        r = J.ler_saida_root('{"ok": false, "mensagem": "O SSD tem particoes MONTADAS."}', 1)
        self.assertEqual((r["ok"], r["cancelado"], r["mensagem"]), (False, False, "O SSD tem particoes MONTADAS."))
        # "ok" com codigo de erro nao e ok
        self.assertFalse(J.ler_saida_root('{"ok": true, "mensagem": "x"}', 1)["ok"])
        # senha cancelada ou pkexec ausente: nao e erro do SSD
        for codigo in (126, 127):
            r = J.ler_saida_root("", codigo)
            self.assertEqual((r["ok"], r["cancelado"]), (False, True))
            self.assertIn("senha", r["mensagem"])
        # o acoes_root.py respondeu de verdade com 127? vale o que ele disse
        self.assertFalse(J.ler_saida_root('{"ok": false, "mensagem": "falhou"}', 127)["cancelado"])
        for lixo in ("Traceback...\nValueError: x", "[1, 2]", '{"mensagem": "sem ok"}', '{"ok": "sim"}', "", None):
            r = J.ler_saida_root(lixo, 1)
            self.assertEqual((r["ok"], r["cancelado"]), (False, False), lixo)
            self.assertIn("código 1", r["mensagem"])

    def test_rodar_com_programa_falso(self):
        vistas = []
        programa = ('import sys, time\nprint("baixando", flush=True)\nprint("PROGRESSO 40%", flush=True)\n'
                    'print("erro de pkexec", file=sys.stderr)\nprint(\'{"ok": true, "mensagem": "feito", "n": 3}\')')
        r = J.rodar_acao([sys.executable, "-c", programa], ao_linha=vistas.append)
        self.assertEqual((r["ok"], r["mensagem"], r["log"], r["dados"]["n"], r["tempo_esgotado"]),
                         (True, "feito", ["baixando", "PROGRESSO 40%"], 3, False))
        self.assertEqual(vistas, ["baixando", "PROGRESSO 40%"])  # o JSON final nao e linha de registro
        self.assertEqual([J.progresso_da_linha(l) for l in vistas + ["PROGRESSO 100%", "PROGRESSO x", None]],
                         [None, 0.4, 1.0, None, None])
        # falha: o que saiu no stderr entra no registro
        r = J.rodar_acao([sys.executable, "-c", 'import sys; print("ruim", file=sys.stderr); '
                                                'print(\'{"ok": false, "mensagem": "recusado"}\'); sys.exit(1)'])
        self.assertEqual((r["ok"], r["mensagem"], r["log"]), (False, "recusado", ["ruim"]))
        # programa ausente = como a senha cancelada (126/127): nao e erro do SSD
        r = J.rodar_acao([os.path.join(RAIZ, "nao-existe-pkexec")])
        self.assertTrue(r["cancelado"])
        r = J.rodar_acao([sys.executable, "-c", "import sys; sys.exit(126)"])
        self.assertTrue(r["cancelado"])
        # tempo esgotado: nao trava, e com matar=True o programa e encerrado
        t0 = time.monotonic()
        r = J.rodar_acao([sys.executable, "-c", "import time; time.sleep(30)"], timeout=0.3)
        self.assertEqual((r["ok"], r["cancelado"], r["tempo_esgotado"]), (False, False, True))
        self.assertLess(time.monotonic() - t0, 5)
        for t in threading.enumerate():  # o programa morto e recolhido
            if t.name == "recolhe-acao":
                t.join(5)
        # um ao_linha que quebra nao derruba a acao
        r = J.rodar_acao([sys.executable, "-c", 'print("a"); print(\'{"ok": true, "mensagem": "m"}\')'],
                         ao_linha=lambda l: 1 / 0)
        self.assertTrue(r["ok"])

    def test_resultado_em_linguagem_simples(self):
        base = {"ok": False, "cancelado": False, "tempo_esgotado": False, "log": [], "dados": {}, "mensagem": "x"}
        self.assertEqual(J.resultado_simples(dict(base, ok=True, mensagem="Pronto."), "Baixar")[:2], ("ok", "Baixar: feito"))
        tipo, titulo, texto = J.resultado_simples(dict(base, cancelado=True), "Ativar")
        self.assertEqual(tipo, "cancelado")
        self.assertIn("Nada foi alterado", texto)
        self.assertEqual(J.resultado_simples(dict(base, tempo_esgotado=True), "Baixar")[0], "tempo")
        for sinal in ("fatal: unable to access: Could not resolve host: github.com", "Temporary failure in name resolution",
                      "Sem internet"):
            self.assertEqual(J.resultado_simples(dict(base, mensagem=sinal), "Baixar")[0], "rede", sinal)
        self.assertEqual(J.resultado_simples(dict(base, log=["curl: (7) Failed to connect"]), "Baixar")[0], "rede")
        self.assertEqual(J.resultado_simples(dict(base, mensagem="O SSD tem partições montadas."), "Preparar"),
                         ("erro", "Preparar: não deu certo", "O SSD tem partições montadas."))

    def test_situacao_do_dispositivo(self):
        base = {"endereco": self.DEV, "id": "1dbe:5636", "driver": "nvme", "rom_mode": True, "montado": False,
                "montagens_conferidas": True, "cdev": None, "cdev_existe": False}
        s = J.situacao_dispositivo(base)
        self.assertEqual((s["dev"], s["pronto"], s["acoes"], s["aceitar_id"], s["bloqueio"]),
                         (self.DEV, False, ("preparar",), False, ""))
        s = J.situacao_dispositivo(dict(base, montado=True))
        self.assertIn("montada", s["bloqueio"])
        self.assertTrue(J.situacao_dispositivo(dict(base, montagens_conferidas=False))["bloqueio"])
        s = J.situacao_dispositivo(dict(base, id="1dbe:5236"))
        self.assertTrue(s["aceitar_id"])
        self.assertIn("ATENÇÃO", s["estado"])
        s = J.situacao_dispositivo(dict(base, driver="vfio-pci", cdev="/dev/vfio/devices/vfio0", cdev_existe=True))
        self.assertEqual((s["pronto"], s["acoes"]), (True, ("desfazer",)))
        s = J.situacao_dispositivo(dict(base, driver="vfio-pci", cdev="/dev/vfio/devices/vfio0", cdev_existe=False))
        self.assertEqual((s["pronto"], s["acoes"]), (False, ("desfazer",)))
        s = J.situacao_dispositivo(dict(base, driver="vfio-pci"))
        self.assertFalse(s["pronto"])
        for lixo in ({"endereco": "x"}, {}, "texto", None):
            s = J.situacao_dispositivo(lixo)
            self.assertEqual((s["pronto"], s["acoes"]), (False, ()))

    def test_avisos_e_frase_pronto(self):
        self.assertTrue(J.pronto_confere("ESTOU PRONTO"))
        self.assertTrue(J.pronto_confere(" ESTOU PRONTO "))
        for ruim in ("", "estou pronto", "ESTOU  PRONTO", "ESTOU PRONT", None):
            self.assertFalse(J.pronto_confere(ruim))
        with open(os.path.join(RAIZ, "scripts", "linux", "06-run.sh"), encoding="utf-8") as f:
            self.assertIn(J.FRASE_PRONTO, f.read())
        self.assertIn("APAGADOS", J.AVISOS_RUN[0])


class RunSoDepoisDoCheck(unittest.TestCase):
    DEV, OUTRO = "0000:01:00.0", "0000:02:00.0"
    ROM = ("SSD-5236", "MN-5236")
    PROG = ("SSD-DRAM-120216-V", "INNOGRIT")
    BOM = ("SSD-DRAM-120216-F", "INNOGRIT")

    def check(self, codigo=0, ident=ROM, modo="check", simulacao=None, dev=DEV):
        m = conectado(modo=modo, simulacao=simulacao, dev=dev)
        m.aplicar(ev(1, "log", texto=f"[inicio] SN='{ident[0]}' MN='{ident[1]}' FR='2.0.0.3'"))
        m.aplicar(ev(2, "log", texto=f"\nModo check: nada foi gravado. ROM mode: {ident == self.ROM}"))
        m.aplicar(ev(3, "fim", codigo=codigo))
        return m

    def test_sem_check_nao_pode(self):
        r = J.RegraRun()
        self.assertFalse(r.pode(self.DEV))
        self.assertFalse(r.pode(None))
        self.assertIn("verificação", r.motivo(self.DEV))
        # um check que esta janela NAO lancou (ja estava rodando) nao libera nada
        self.assertFalse(r.fim(self.check()))
        self.assertFalse(r.pode(self.DEV))

    def test_check_ok_libera_so_o_mesmo_dispositivo(self):
        r = J.RegraRun()
        r.check_lancado(self.DEV)
        self.assertFalse(r.pode(self.DEV))  # ainda rodando
        self.assertTrue(r.fim(self.check()))
        self.assertTrue(r.pode(self.DEV))
        self.assertFalse(r.pode(self.OUTRO))
        self.assertIn(self.DEV, r.motivo(self.OUTRO))
        self.assertEqual(r.ident[:2], self.ROM)  # a tela de avisos mostra modelo e serie
        self.assertIn("ROM mode", r.motivo(self.DEV))
        self.assertFalse(r.fim(self.check()))  # um "fim" repetido nao muda nada
        self.assertTrue(r.pode(self.DEV))

    def test_parado_no_programmer_tambem_libera_e_explica(self):
        r = J.RegraRun()
        r.check_lancado(self.DEV)
        self.assertTrue(r.fim(self.check(ident=self.PROG)))
        self.assertTrue(r.pode(self.DEV))
        self.assertIn("programmer", r.motivo(self.DEV))

    def test_ssd_saudavel_nao_libera_e_explica(self):
        r = J.RegraRun()
        r.check_lancado(self.DEV)
        self.assertFalse(r.fim(self.check(ident=self.BOM)))
        self.assertFalse(r.pode(self.DEV))
        self.assertIn("NÃO está em ROM mode", r.motivo(self.DEV))
        self.assertIn("não há o que recuperar", r.motivo(self.DEV))

    def test_o_que_nao_libera(self):
        casos = [dict(codigo=3), dict(codigo=2), dict(modo="run"), dict(simulacao="ok"),
                 dict(dev=self.OUTRO), dict(dev=None)]  # o "ola" tem de dizer o MESMO dispositivo
        for caso in casos:
            r = J.RegraRun()
            r.check_lancado(self.DEV)
            self.assertFalse(r.fim(self.check(**caso)), caso)
            self.assertFalse(r.pode(self.DEV), caso)
        r = J.RegraRun()
        r.check_lancado(self.DEV)
        r.fim(self.check(codigo=3))
        self.assertIn("não terminou bem", r.motivo(self.DEV))

    def test_liberacao_cai_com_mudanca_ou_run(self):
        for derruba in ("invalidar", "run_lancado"):
            r = J.RegraRun()
            r.check_lancado(self.DEV)
            r.fim(self.check())
            getattr(r, derruba)()
            self.assertFalse(r.pode(self.DEV))
        r = J.RegraRun()
        r.check_lancado(self.DEV)
        r.fim(self.check())
        r.check_lancado(self.OUTRO)  # novo check, de outro disco: a liberacao antiga cai na hora
        self.assertFalse(r.pode(self.DEV))
        self.assertFalse(r.fim(self.check(codigo=3, dev=self.OUTRO)))
        self.assertFalse(r.pode(self.OUTRO))

    def test_o_estado_salvo_nunca_libera(self):
        with tempfile.TemporaryDirectory() as pasta:
            e = J.Estado(os.path.join(pasta, "estado.json"))
            e.salvar(ultimo_check={"dev": self.DEV, "quando": 1.0, "estado": "rom"}, dispositivo=self.DEV)
            self.assertFalse(J.RegraRun().pode(J.Estado.carregar(e.caminho)["dispositivo"]))


class Assistente(unittest.TestCase):
    def test_tela(self):
        m = J.Modelo()
        for tela in ("inicio", "simulacao", "dispositivo", "avisos"):
            self.assertEqual(J.tela_recuperacao(m, tela), tela)
        self.assertEqual(J.tela_recuperacao(m, "inventada"), "inicio")
        m.aplicar(OLA)  # com executor conhecido, sempre o fluxo (inclusive ao abrir a janela)
        self.assertEqual(J.tela_recuperacao(m, "avisos"), "fluxo")

    def test_progresso(self):
        m = conectado()
        self.assertEqual(J.progresso(m)[0], 0.0)
        anterior = 0.0
        for i, nome in enumerate(J.NOMES_ETAPAS, 1):
            m.aplicar(ev(i, "etapa", nome=nome))
            fracao, titulo, explica = J.progresso(m)
            self.assertTrue(anterior < fracao < 1.0 and titulo and explica, nome)
            anterior = fracao
        m.aplicar(pedido(20, 1, "hold", codigo=0, texto="FIM. AGORA: desligue o PC"))
        self.assertEqual(J.progresso(m)[0], 1.0)
        self.assertIn("corte de energia", J.progresso(m)[1])
        m = conectado()
        m.aplicar(ev(1, "etapa", nome="loader"))
        m.aplicar(pedido(2, 1, "hold", codigo=3))
        self.assertIn("segurando", J.progresso(m)[1])
        m.aplicar(ev(3, "fim", codigo=3))
        self.assertEqual(J.progresso(m)[0], 1.0)
        self.assertIn("Não terminou bem", J.progresso(m)[1])
        m = conectado(modo="check")
        m.aplicar(ev(1, "etapa", nome="identificacao"))
        self.assertEqual(J.progresso(m)[0], 0.75)
        self.assertEqual(set(J.EXPLICA_ETAPA), set(J.NOMES_ETAPAS))

    def test_ilustracoes_proprias_e_bem_formadas(self):
        import xml.etree.ElementTree as ET
        self.assertEqual(sorted(os.listdir(J.ILUSTRACOES)), sorted(list(J.ILUSTRACAO) + ["icone.svg"]))
        ET.parse(J.ICONE)
        for nome in J.ILUSTRACAO:  # a cor neutra vira a do tema: contraste nos dois temas
            claro, escuro = J.svg_para_tema(nome, False), J.svg_para_tema(nome, True)
            with open(os.path.join(J.ILUSTRACOES, nome), "rb") as f:
                self.assertIn(J.COR_NEUTRA.encode(), f.read(), nome)
            self.assertNotIn(J.COR_NEUTRA.encode(), claro + escuro)
            self.assertIn(J.COR_TEMA[False].encode(), claro)
            self.assertIn(J.COR_TEMA[True].encode(), escuro)
            ET.fromstring(claro), ET.fromstring(escuro)

        def luminancia(cor):
            canais = [int(cor[i:i + 2], 16) / 255 for i in (1, 3, 5)]
            r, g, b = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in canais]
            return 0.2126 * r + 0.7152 * g + 0.0722 * b

        def contraste(a, b):
            la, lb = sorted((luminancia(a), luminancia(b)), reverse=True)
            return (la + 0.05) / (lb + 0.05)

        self.assertGreaterEqual(contraste(J.COR_TEMA[False], "#fafafa"), 4.5)
        self.assertGreaterEqual(contraste(J.COR_TEMA[True], "#242424"), 4.5)
        for nome, descricao in J.ILUSTRACAO.items():
            raiz = ET.parse(os.path.join(J.ILUSTRACOES, nome)).getroot()
            self.assertEqual(raiz.tag, "{http://www.w3.org/2000/svg}svg", nome)
            self.assertTrue(descricao)
            tags = {e.tag.split("}")[1] for e in raiz.iter()}
            self.assertIn("title", tags, nome)
            self.assertFalse(tags & {"image", "script", "use", "foreignObject"}, nome)  # nada embutido de fora


class EstadoSalvo(unittest.TestCase):
    def setUp(self):
        self.pasta = tempfile.mkdtemp(prefix="ig5236-estado-")
        self.addCleanup(shutil.rmtree, self.pasta, ignore_errors=True)
        self.caminho = os.path.join(self.pasta, "sub", "estado.json")

    def test_ausente_abre_do_zero_na_boas_vindas(self):
        e = J.Estado.carregar(self.caminho)
        self.assertEqual((e["boas_vindas"], e["passos"], e["dispositivo"], e["gravacao_fim"], e.problema),
                         (False, [], None, None, None))
        self.assertEqual(J.pagina_inicial(e), "inicio")
        self.assertFalse(os.path.exists(self.caminho))  # so ler nao cria nada

    def test_grava_e_le_de_volta(self):
        e = J.Estado.carregar(self.caminho)
        self.assertTrue(e.salvar(boas_vindas=True, passos=["dependencias", "upstream"], dispositivo="0000:01:00.0"))
        self.assertEqual(os.listdir(os.path.dirname(self.caminho)), ["estado.json"])  # sem temporario sobrando
        outro = J.Estado.carregar(self.caminho)
        self.assertEqual((outro["boas_vindas"], outro["passos"], outro["dispositivo"]),
                         (True, ["dependencias", "upstream"], "0000:01:00.0"))
        self.assertEqual(J.pagina_inicial(outro), "preparacao")
        with self.assertRaises(KeyError):
            e.salvar(inventado=1)

    def test_depois_da_gravacao_abre_na_pos_recuperacao(self):
        e = J.Estado.carregar(self.caminho)
        e.salvar(boas_vindas=True)
        e.gravacao_terminou("0000:01:00.0")
        e = J.Estado.carregar(self.caminho)
        self.assertEqual(J.pagina_inicial(e), "pos")
        self.assertIn("SEM energia", J.proximo_pos(e))
        e.marca_pos("cortou")
        self.assertIn("relatório", J.proximo_pos(J.Estado.carregar(self.caminho)))
        e.marca_pos("relatorio")
        self.assertIn("saúde", J.proximo_pos(e))
        e.marca_pos("smart")
        self.assertIn("testar", J.proximo_pos(e))
        e.marca_pos("f3")
        self.assertIn("backup", J.proximo_pos(e))
        self.assertEqual(J.pagina_inicial(e), "pos")
        e.recomecar()
        self.assertEqual(J.pagina_inicial(J.Estado.carregar(self.caminho)), "preparacao")

    def test_arquivo_corrompido_nunca_impede_de_abrir(self):
        os.makedirs(os.path.dirname(self.caminho))
        for lixo in (b"", b"{", b"[1, 2]", b"\xff\xfe\x00", b'"texto"', b"null",
                     b'{"boas_vindas": "sim", "passos": "x", "dispositivo": 5, "pos": [], "gravacao_fim": 3}',
                     b'{"dispositivo": "; rm -rf /", "passos": [1, "upstream", null]}'):
            with open(self.caminho, "wb") as f:
                f.write(lixo)
            e = J.Estado.carregar(self.caminho)
            self.assertEqual((e["boas_vindas"], e["dispositivo"], e["gravacao_fim"], e["pos"]), (False, None, None, {}), lixo)
            self.assertIn(e["passos"], ([], ["upstream"]))
            self.assertEqual(J.pagina_inicial(e), "inicio")
            self.assertTrue(e.salvar(boas_vindas=True))  # e da para gravar por cima
        os.unlink(self.caminho)
        os.mkdir(self.caminho)  # nem um diretorio no lugar do arquivo derruba
        e = J.Estado.carregar(self.caminho)
        self.assertIsNotNone(e.problema)
        self.assertFalse(e.salvar(boas_vindas=True))
        self.assertTrue(e["boas_vindas"])  # o app segue com o estado na memoria

    def test_sem_permissao_de_escrita_nao_levanta(self):
        if os.geteuid() == 0:
            self.skipTest("root escreve em qualquer lugar")
        tranca = os.path.join(self.pasta, "tranca")
        os.mkdir(tranca, 0o500)
        self.addCleanup(os.chmod, tranca, 0o700)
        self.assertFalse(J.Estado.carregar(os.path.join(tranca, "x", "estado.json")).salvar(boas_vindas=True))

    def test_pasta_padrao_respeita_xdg(self):
        from unittest import mock
        with mock.patch.dict(os.environ, {"XDG_STATE_HOME": "/x/state", "XDG_DATA_HOME": "/x/share"}):
            self.assertEqual(J.pasta_estado(), "/x/state/ig5236")
            self.assertEqual(J.caminho_atalho(), "/x/share/applications/ig5236-recuperacao.desktop")
        with mock.patch.dict(os.environ, {"HOME": "/home/alguem"}):
            for var in ("XDG_STATE_HOME", "XDG_DATA_HOME"):
                os.environ.pop(var, None)
            self.assertEqual(J.pasta_estado(), "/home/alguem/.local/state/ig5236")
            self.assertEqual(J.caminho_atalho(), "/home/alguem/.local/share/applications/ig5236-recuperacao.desktop")

    def test_atalho_do_menu(self):
        destino = os.path.join(self.pasta, "apps", "ig5236-recuperacao.desktop")
        self.assertFalse(J.atalho_existe(destino))
        self.assertEqual(J.criar_atalho(destino), destino)
        self.assertTrue(J.atalho_existe(destino))
        self.assertEqual(os.listdir(os.path.dirname(destino)), ["ig5236-recuperacao.desktop"])
        with open(destino, encoding="utf-8") as f:
            linhas = f.read().splitlines()
        self.assertEqual(linhas[0], "[Desktop Entry]")
        campos = dict(l.split("=", 1) for l in linhas[1:] if l)
        janela = os.path.join(RAIZ, "tools", "janela.py")
        self.assertEqual(campos["Exec"], f'/usr/bin/python3 -B -I "{janela}"')
        self.assertTrue(J.atalho_dispensado(destino, instalado=False))
        self.assertFalse(J.atalho_dispensado(destino + ".outro", instalado=False))
        self.assertTrue(J.atalho_dispensado(destino + ".outro", instalado=True))  # o pacote ja traz o dele
        self.assertTrue(os.path.isabs(janela) and os.path.isfile(janela))
        self.assertEqual((campos["Type"], campos["Terminal"]), ("Application", "false"))
        self.assertEqual(campos["StartupWMClass"], J.APP_ID)
        self.assertEqual(campos["Icon"], J.ICONE)
        self.assertTrue(os.path.isfile(campos["Icon"]))
        self.assertIn("IG5236", campos["Name"])
        # caminho com espaco e caracteres especiais continua um argumento so
        texto = J.texto_atalho(raiz='/home/a b/re"cu$p`100%')
        self.assertIn('Exec=/usr/bin/python3 -B -I "/home/a b/re\\"cu\\$p\\`100%%/tools/janela.py"', texto)
        with self.assertRaises(ValueError):
            J.texto_atalho(raiz="/home/x\nExec=mal")


class DoDiagnosticoAosBotoes(unittest.TestCase):
    def item(self, id_, estado, detalhe="detalhe"):
        return {"id": id_, "titulo": id_, "estado": estado, "detalhe": detalhe, "correcao": "sudo x"}

    def test_mapa_item_acao(self):
        esperado = {"programas": "dependencias", "interface": "dependencias", "upstream": "baixar-upstream",
                    "firmware": "baixar-firmware", "iommufd": "iommufd"}
        self.assertEqual(J.ACAO_DO_ITEM, esperado)
        # driver em erro (SSD parado ou preparo incompleto) nao ganha "Preparar": o certo e outro
        self.assertIsNone(J.acao_do_item(self.item("driver", "erro")))
        self.assertEqual(J.orientacao_do_item(self.item("iommu", "aviso")), "")
        for id_, acao in esperado.items():
            for estado in ("aviso", "erro"):
                self.assertEqual(J.acao_do_item(self.item(id_, estado)), acao)
            self.assertIsNone(J.acao_do_item(self.item(id_, "ok")))
            self.assertIn(acao, J.ROTULO_ACAO)
        for lixo in (None, "x", {}):
            self.assertIsNone(J.acao_do_item(lixo))
            self.assertEqual(J.orientacao_do_item(lixo), "")

    def test_itens_sem_acao_tem_orientacao_sem_comando(self):
        for id_ in J.ORIENTACAO:
            self.assertIsNone(J.acao_do_item(self.item(id_, "erro")))
            texto = J.orientacao_do_item(self.item(id_, "erro"))
            self.assertTrue(texto, id_)
            self.assertNotIn("sudo", texto)
            self.assertEqual(J.orientacao_do_item(self.item(id_, "ok")), "")
        self.assertIn("dispositivo", J.ORIENTACAO)
        self.assertIn("M.2", J.orientacao_do_item(self.item("dispositivo", "erro")))
        self.assertEqual(J.orientacao_do_item(self.item("inventado", "erro")), "")

    def test_passos_da_preparacao(self):
        dev = {"endereco": "0000:01:00.0", "id": "1dbe:5636", "driver": "nvme", "montado": False,
               "montagens_conferidas": True}
        passos = J.passos_preparacao([], [])
        self.assertEqual([p["id"] for p in passos], ["dependencias", "upstream", "firmware", "iommufd", "vfio"])
        self.assertEqual([p["acao"] for p in passos],
                         ["dependencias", "baixar-upstream", "baixar-firmware", "iommufd", "preparar"])
        itens = [self.item("programas", "ok"), self.item("interface", "aviso", "falta x"), self.item("upstream", "erro", "ausente"),
                 self.item("firmware", "ok", "confere"), self.item("iommufd", "aviso"), self.item("driver", "info")]
        passos = {p["id"]: p for p in J.passos_preparacao(itens, [dev])}
        self.assertEqual({k: p["estado"] for k, p in passos.items()},
                         {"dependencias": "pendente", "upstream": "pendente", "firmware": "feito",
                          "iommufd": "pendente", "vfio": "pendente"})
        self.assertEqual(J.proximo_passo(J.passos_preparacao(itens, [dev]))["id"], "dependencias")
        # a ultima tentativa falhou: o passo aparece com erro (ate dar certo)
        passos = {p["id"]: p["estado"] for p in J.passos_preparacao(itens, [dev], falhas={"upstream", "firmware"})}
        self.assertEqual((passos["upstream"], passos["firmware"]), ("erro", "feito"))
        tudo = [self.item(i, "ok") for i in ("programas", "interface", "upstream", "firmware", "iommufd", "driver")]
        pronto = dict(dev, driver="vfio-pci", cdev="/dev/vfio/devices/vfio0", cdev_existe=True)
        passos = J.passos_preparacao(tudo, [pronto])
        self.assertEqual({p["estado"] for p in passos}, {"feito"})
        self.assertIsNone(J.proximo_passo(passos))
        # instalado: o projeto de base vem no aplicativo; o firmware tambem, se a conferencia disser
        ruins = [self.item("upstream", "erro", "ausente"), self.item("firmware", "erro", "faltando")]
        passos = {p["id"]: p for p in J.passos_preparacao(ruins, [dev], instalado=True)}
        self.assertEqual((passos["upstream"]["estado"], passos["upstream"]["detalhe"], passos["upstream"]["incluido"]),
                         ("feito", "Incluído no aplicativo.", True))
        self.assertEqual((passos["firmware"]["estado"], passos["firmware"]["incluido"]), ("pendente", False))
        passos = {p["id"]: p for p in J.passos_preparacao(ruins, [dev], instalado=True, fw_embutido=True)}
        self.assertEqual((passos["firmware"]["estado"], passos["firmware"]["detalhe"], passos["firmware"]["incluido"]),
                         ("feito", "Incluído no aplicativo.", True))
        passos = {p["id"]: p for p in J.passos_preparacao(ruins, [dev], instalado=False)}
        self.assertEqual((passos["upstream"]["estado"], passos["upstream"]["incluido"]), ("pendente", False))
        self.assertIn("51.530.689 bytes", J.TEXTO_FIRMWARE)
        self.assertIn("NÃO execute", J.TEXTO_FIRMWARE)
        self.assertTrue(J.URL_FIRMWARE.startswith("https://"))



class SsdTravado(unittest.TestCase):
    def test_sem_preparar_e_com_explicacao(self):
        d = {"endereco": "0000:77:00.0", "id": "1dbe:5236", "driver": None, "travado": True,
             "montado": False, "montagens_conferidas": True, "blocos": []}
        s = J.situacao_dispositivo(d)
        self.assertNotIn("preparar", s["acoes"])
        self.assertIn("Firmware travado", s["estado"])
        d["travado"] = False  # o mesmo SSD sem o sinal de travado continua oferecendo (com o aviso de ID)
        self.assertIn("preparar", J.situacao_dispositivo(d)["acoes"])

    def test_regra_explica_o_check_travado(self):
        r = J.RegraRun()
        r.visto = ("0000:77:00.0", "travado")
        self.assertIn("não ficou pronto", r.motivo("0000:77:00.0"))
        self.assertFalse(r.pode("0000:77:00.0"))


class PassoDoSsdTravado(unittest.TestCase):
    def test_passo_bloqueado_sem_mandar_preparar(self):
        d = {"endereco": "0000:77:00.0", "id": "1dbe:5236", "driver": None, "travado": True,
             "montado": False, "montagens_conferidas": True, "blocos": []}
        p = next(x for x in J.passos_preparacao([], devs=[d]) if x["id"] == "vfio")
        self.assertEqual(p["estado"], "bloqueado")
        self.assertNotIn("botão", p["detalhe"])


class PassoDoSsd(unittest.TestCase):
    def test_sem_ssd_espera_e_nao_oferece_botao(self):
        p = next(x for x in J.passos_preparacao([], devs=()) if x["id"] == "vfio")
        self.assertEqual(p["estado"], "aguardando")
        self.assertIn("aparece", p["detalhe"])

class PosRecuperacao(unittest.TestCase):
    def test_discos_recuperados(self):
        gb = 1000 ** 3
        devs = [
            {"endereco": "0000:01:00.0", "id": "1dbe:5236", "driver": "nvme", "rom_mode": False, "montado": False,
             "blocos": [{"nome": "nvme1n1", "tamanho_bytes": 2000 * gb}, {"nome": "nvme1n1p1", "tamanho_bytes": gb}]},
            {"endereco": "0000:02:00.0", "id": "1dbe:5636", "driver": "nvme", "rom_mode": True,
             "blocos": [{"nome": "nvme2n1", "tamanho_bytes": 2 * gb}]},          # ainda travado: fora
            {"endereco": "0000:03:00.0", "id": "1dbe:5236", "driver": "vfio-pci", "blocos": []},  # no vfio: fora
        ]
        discos = J.discos_recuperados(devs)
        self.assertEqual([(d["dev"], d["disco"], d["tamanho_bytes"], d["montado"]) for d in discos],
                         [("0000:01:00.0", "nvme1n1", 2000 * gb, False)])
        self.assertEqual(J.capacidade_legivel(2000 * gb), "2,00 TB")
        self.assertEqual(J.capacidade_legivel(2 * gb), "2,0 GB")
        self.assertIn("desconhecido", J.capacidade_legivel(None))
        self.assertIsNone(J.disco_do_dispositivo({"blocos": [{"nome": "dm-0"}, {"nome": "nvme0n1p2"}]}))

    def test_nome_do_disco_tem_de_ser_digitado_igual(self):
        self.assertTrue(J.nome_confere("nvme1n1", "nvme1n1"))
        self.assertTrue(J.nome_confere(" nvme1n1 ", "nvme1n1"))
        for ruim in ("", "nvme1n", "NVME1N1", "nvme0n1", "/dev/nvme1n1", None):
            self.assertFalse(J.nome_confere(ruim, "nvme1n1"), ruim)
        self.assertFalse(J.nome_confere("", ""))
        self.assertFalse(J.nome_confere("x", None))

    def test_resultado_do_teste(self):
        bom = ["ETAPA lendo (f3read)", "  Data OK: 93.13 GB (195312500 sectors)", "Data LOST: 0.00 Byte (0 sectors)",
               "\t       Corrupted: 0.00 Byte (0 sectors)", "\tSlightly changed: 0.00 Byte (0 sectors)",
               "\t     Overwritten: 0.00 Byte (0 sectors)"]
        self.assertIsNone(J.resultado_f3([]))
        self.assertIsNone(J.resultado_f3(bom[:2]))
        self.assertIs(J.resultado_f3(bom), True)
        self.assertIs(J.resultado_f3(bom + ["RESULTADO APROVADO: Data LOST: 0.00 Byte (0 sectors)"]), True)
        ruim = bom[:2] + ["Data LOST: 1.50 GB (3145728 sectors)", "\t       Corrupted: 1.50 GB (3145728 sectors)"]
        self.assertIs(J.resultado_f3(ruim), False)
        self.assertIs(J.resultado_f3(ruim + ["RESULTADO REPROVADO: Data LOST: 1.50 GB"]), False)
        self.assertIs(J.resultado_f3(["RESULTADO REPROVADO: Data LOST: ?"]), False)
        # perda zero, mas algo corrompido: reprovado mesmo que a ultima linha diga aprovado
        meio = bom[:3] + ["\t       Corrupted: 4.00 KB (8 sectors)"]
        self.assertIs(J.resultado_f3(meio), False)
        self.assertIs(J.resultado_f3(meio + ["RESULTADO APROVADO: Data LOST: 0.00 Byte"]), False)
        self.assertEqual([J.classifica_f3(l) for l in (bom[0], bom[1], bom[2], ruim[2], "RESULTADO APROVADO: x",
                                                       "RESULTADO REPROVADO: x")],
                         ["etapa", "", "ok", "erro", "ok", "erro"])
        self.assertEqual(J.etapa_f3(["ETAPA formatando", "x", "ETAPA escrevendo (f3write)", "y"]), "escrevendo (f3write)")
        self.assertEqual(J.etapa_f3(["x"]), "")

    def test_cauda_acompanha_o_arquivo(self):
        with tempfile.TemporaryDirectory() as pasta:
            caminho = os.path.join(pasta, "f3.log")
            c = J.Cauda(caminho)
            self.assertEqual(c.ler(), [])  # ainda nao existe
            with open(caminho, "w") as f:
                f.write("um\ndois\ntr")
            self.assertEqual(c.ler(), ["um", "dois"])  # a linha pela metade espera
            self.assertEqual(c.ler(), [])
            with open(caminho, "a") as f:
                f.write("es\nquatro\n")
            self.assertEqual(c.ler(), ["tres", "quatro"])
            with open(caminho, "w") as f:  # arquivo recomecado
                f.write("novo\n")
            self.assertEqual(c.ler(), ["novo"])
            with open(caminho, "w") as f:
                f.write("".join(f"l{i}\n" for i in range(5)))
            partes = J.ler_log_em_partes(caminho, 2)
            self.assertEqual([len(p) for p in partes], [2, 2, 1])
            self.assertEqual(partes[0][0], ("l0", ""))


class Ambiente(unittest.TestCase):
    def test_versoes(self):
        self.assertEqual(J.versoes_ok((4, 12), (1, 5)), (True, ""))
        self.assertTrue(J.versoes_ok((4, 22), (1, 9))[0])
        self.assertTrue(J.versoes_ok((5, 0), (2, 0))[0])
        for gtk, adw in (((4, 10), (1, 5)), ((4, 12), (1, 4)), ((3, 24), (1, 9))):
            ok, texto = J.versoes_ok(gtk, adw)
            self.assertFalse(ok)
            self.assertIn(f"GTK {gtk[0]}.{gtk[1]}", texto)

    def test_agente_de_senha(self):
        with tempfile.TemporaryDirectory() as proc:
            self.assertIsNone(J.agente_polkit(os.path.join(proc, "nao-existe")))

            def processo(pid, nome):
                os.mkdir(os.path.join(proc, pid))
                with open(os.path.join(proc, pid, "comm"), "w") as f:
                    f.write(nome + "\n")

            processo("10", "bash")
            self.assertFalse(J.agente_polkit(proc))
            processo("11", "polkit-gnome-au")  # o nome vem cortado em 15 letras
            self.assertIs(J.agente_polkit(proc), True)
        self.assertIn("janela própria", J.texto_senha(True))
        for sem in (False, None):  # sem saber, o texto nao promete janela nenhuma
            self.assertIn("se nenhuma janela de senha aparecer", J.texto_senha(sem))


class Bomba:
    """Faz o papel da janela: tira da fila da Conexao e aplica no Modelo, numa thread so."""

    def __init__(self, pasta, intervalo=0.1):
        self.m = J.Modelo()
        self.c = J.Conexao(lambda: self.m.ultimo, pastas=[pasta], intervalo=intervalo)
        self.estados, self.efeitos = [], []
        self.c.iniciar()

    def ate(self, cond, prazo=10, ao_aplicar=None):
        fim = time.monotonic() + prazo
        while not cond():
            try:
                item = self.c.fila.get(timeout=max(0.01, fim - time.monotonic()))
            except queue.Empty:
                raise AssertionError(f"prazo estourado; estados={self.estados} ultimo={self.m.ultimo}")
            if item[0] == "estado":
                self.estados.append(item[1])
                if item[1] != "conectado":
                    self.m.conexao_caiu()
            elif self.c.atual(item):
                for efeito in self.m.aplicar(item[1]):
                    self.efeitos.append(efeito)
                    if efeito[0] == "reiniciar":
                        self.c.reiniciar()
                if ao_aplicar:
                    ao_aplicar()

    def textos(self):
        return [t.split(" ", 1)[1] for t, _ in self.m.linhas]


class ComServidor(unittest.TestCase):
    """Conexao + Modelo contra o servidor do executor de verdade, dentro deste processo."""

    def setUp(self):
        self.pasta = tempfile.mkdtemp(prefix="ig5236-janela-")
        self.servidores, self.bombas = [], []
        self.sobe()

    def sobe(self, pid=1, simulacao="teste"):
        self.registro = E.Registro()
        self.ui = E.UiSocket(self.registro)
        self.servidor = E.Servidor(self.pasta, os.getuid(), self.registro, self.ui,
                                   {"pid": pid, "modo": "run", "simulacao": simulacao, "escala": 1.0})
        self.servidor.iniciar()
        self.servidores.append(self.servidor)

    def derruba(self):
        """Como o executor saindo: fecha o socket e as conexoes abertas."""
        self.servidor.fechar()
        for c in list(self.registro.clientes):
            c.fechar()
        os.close(self.servidor.trava)

    def bomba(self):
        b = Bomba(self.pasta)
        self.bombas.append(b)
        return b

    def tearDown(self):
        for b in self.bombas:
            b.c.parar()
        for s in self.servidores:
            s.fechar()
            try:
                os.close(s.trava)
            except OSError:
                pass
        for b in self.bombas:
            b.c.thread.join(3)
        shutil.rmtree(self.pasta, ignore_errors=True)

    def log(self, *textos):
        for t in textos:
            self.registro.publicar({"tipo": "log", "texto": t})

    def test_sondar(self):
        self.assertEqual(J.sondar(self.pasta)["pid"], 1)
        self.assertIsNone(J.sondar(os.path.join(self.pasta, "vazia")))
        self.assertEqual(self.ui.respostas.qsize(), 0)
        self.assertFalse(self.servidor.tchau.is_set())  # sondar nao encerra nada

    def test_sem_executor_fica_procurando_e_conecta_quando_ele_aparece(self):
        self.derruba()
        b = self.bomba()
        b.ate(lambda: "procurando" in b.estados)
        time.sleep(0.3)
        self.assertEqual(b.c.estado, "procurando")
        self.sobe()
        self.log("oi")
        b.ate(lambda: b.textos() == ["oi"])
        self.assertEqual(b.c.estado, "conectado")

    def test_queda_e_reconexao_pedem_so_o_que_falta(self):
        self.log("a0", "a1")
        b = self.bomba()
        b.ate(lambda: b.m.ultimo == 2)
        for c in list(self.registro.clientes):  # a conexao cai; o executor segue
            c.fechar()
        self.log("a2", "a3")
        b.ate(lambda: b.m.ultimo == 4)
        self.assertEqual(b.textos(), ["a0", "a1", "a2", "a3"])  # sem buraco nem repeticao
        self.assertEqual(b.c.desde_enviado, 2)  # a reconexao pediu so o que vinha depois do ultimo visto
        self.assertIn("reconectando", b.estados)
        self.assertEqual(b.estados[-1], "conectado")

    def test_pedidos_respondidos_pelo_modelo(self):
        b = self.bomba()
        b.ate(lambda: b.m.ola is not None)
        t, r = self.em_thread(self.ui.confirmar, "confirma?", "SIM QUERO")
        b.ate(lambda: b.m.pedido is not None)
        self.assertIsNone(b.m.resposta("continuar", "sim quero"))
        self.assertTrue(b.c.enviar(b.m.resposta("continuar", "SIM QUERO")))
        t.join(5)
        self.assertIs(r["v"], True)
        b.ate(lambda: b.m.pedido is None)
        # etapa destrutiva: ABORTAR chega como texto diferente da frase
        self.ui.pedir_frase("apagar?", "APAGAR E GRAVAR RDISK")
        b.ate(lambda: b.m.pedido is not None)
        b.c.enviar(b.m.resposta("abortar"))
        self.assertEqual(self.ui.ler(5), "ABORTAR")
        # hold: encerrar manda "" e o pedido fecha
        self.ui.segurando("Abortado pelo usuario", 3)
        b.ate(lambda: b.m.pedido is not None and b.m.pedido["modo"] == "hold")
        msg = b.m.resposta("encerrar")
        b.c.enviar(msg)
        b.m.marcar_enviada(msg)
        self.assertEqual(self.ui.ler(5), "")
        b.ate(lambda: b.m.pedido is None)

    def em_thread(self, f, *a):
        import threading
        r = {}
        t = threading.Thread(target=lambda: r.setdefault("v", f(*a)), daemon=True)
        t.start()
        return t, r

    def test_fim_manda_tchau_e_para_de_reconectar(self):
        b = self.bomba()
        b.ate(lambda: b.m.ola is not None)
        self.registro.publicar({"tipo": "fim", "codigo": 0})
        time.sleep(0.3)  # o primeiro "tchau" chega antes de o executor registrar o proprio fim: e ignorado
        self.assertFalse(self.servidor.tchau.is_set())
        self.servidor.terminou.set()
        self.assertTrue(self.servidor.tchau.wait(5))  # a Conexao insiste
        self.derruba()
        b.ate(lambda: b.estados[-1] == "terminado")
        self.assertEqual((b.m.codigo, b.m.em_andamento()), (0, False))
        # a proxima execucao: retomar() volta a procurar, e o modelo novo comeca do zero
        self.sobe(pid=2)
        self.log("nova")
        b.m.zerar()
        b.c.retomar()
        b.ate(lambda: b.textos() == ["nova"])
        self.assertEqual(b.m.pid, 2)

    def test_outro_executor_no_meio_recomeca_do_zero(self):
        self.log("a0", "a1", "a2")
        b = self.bomba()
        b.ate(lambda: b.m.ultimo == 3)
        self.derruba()            # o executor morreu sem "fim"
        self.sobe(pid=2)
        self.log("b0")
        b.ate(lambda: b.m.pid == 2 and b.m.ultimo == 1)
        self.assertEqual(b.textos(), ["b0"])
        self.assertIn("reiniciar", [e[0] for e in b.efeitos])

    def test_ola_antigo_na_fila_nao_vale_depois_de_reiniciar(self):
        self.log("a0", "a1")
        c = J.Conexao(lambda: 0, pastas=[self.pasta], intervalo=0.1)
        self.addCleanup(c.parar)
        c.iniciar()
        velhos = []
        while len([i for i in velhos if i[0] == "msg"]) < 3:  # ola + 2 eventos, ainda nao aplicados
            velhos.append(c.fila.get(timeout=5))
        self.assertTrue(all(c.atual(i) for i in velhos))
        c.reiniciar()  # como a janela faz ao zerar o modelo
        self.assertEqual([c.atual(i) for i in velhos if i[0] == "msg"], [False, False, False])
        novos = []
        while len([i for i in novos if i[0] == "msg" and c.atual(i)]) < 3:
            novos.append(c.fila.get(timeout=5))
        m = J.Modelo()
        for item in velhos + novos:
            if item[0] == "msg" and c.atual(item):
                m.aplicar(item[1])
        self.assertEqual([t for t, _ in m.linhas if t.endswith(("a0", "a1"))].__len__(), 2)  # uma vez so, sem pular
        c.parar()
        c.thread.join(3)

    def test_encerrar_simulacao_responde_e_libera(self):
        self.servidor.terminou.set()
        respostas = []

        def fluxo():  # um executor simulado parado na confirmacao destrutiva
            self.ui.pedir_frase("apagar?", "APAGAR E GRAVAR RDISK")
            respostas.append(self.ui.ler(5))
            self.ui.segurando("Abortado pelo usuario", 3)
            respostas.append(self.ui.ler(5))
            self.registro.publicar({"tipo": "fim", "codigo": 3})

        t = threading.Thread(target=fluxo, daemon=True)
        t.start()
        self.assertEqual(J.encerrar_simulacao(self.pasta, prazo=10), "encerrada")
        t.join(5)
        self.assertEqual(respostas[0], "ABORTAR")
        self.assertEqual(len(respostas), 2)
        self.assertTrue(self.servidor.tchau.wait(5))

    def test_encerrar_simulacao_nao_toca_em_executor_real(self):
        self.derruba()
        self.sobe(simulacao=None)
        self.ui.segurando("FALHOU a gravacao do loader.", 3)
        self.assertEqual(J.encerrar_simulacao(self.pasta, prazo=2), "real")
        self.assertIsNone(self.ui.ler(0.3))  # o hold do executor real continua intacto
        self.assertFalse(self.servidor.tchau.is_set())
        self.assertEqual(J.encerrar_simulacao(os.path.join(self.pasta, "vazia"), prazo=1), "sumiu")


    def test_parar_nao_manda_nada_ao_executor(self):
        b = self.bomba()
        b.ate(lambda: b.m.ola is not None)
        self.ui.segurando("segurando", 3)
        b.ate(lambda: b.m.pedido is not None)
        b.c.parar()               # a janela fechou
        b.c.thread.join(3)
        self.assertFalse(b.c.thread.is_alive())
        self.assertFalse(b.c.enviar({"tipo": "tchau"}))
        self.assertIsNone(self.ui.ler(0.3))  # o hold continua
        self.assertFalse(self.servidor.tchau.is_set())


@unittest.skipUnless(os.path.isfile(os.path.join(RAIZ, "tools", "simulador.py")), "tools/simulador.py ausente")
@unittest.skipUnless(os.path.isdir(os.path.join(RAIZ, "vendor", "netac-nv7000-recovery")), "vendor/ ausente")
class PontaAPonta(unittest.TestCase):
    """Lanca o executor de verdade em modo simulacao e o conduz ate o fim so com o modelo."""

    def setUp(self):
        self.pasta = tempfile.mkdtemp(prefix="ig5236-janela-")
        self.addCleanup(shutil.rmtree, self.pasta, ignore_errors=True)
        self.sock, self.logs = os.path.join(self.pasta, "s"), os.path.join(self.pasta, "logs")

    def lanca(self, modo, cenario):
        proc, erros = J.lancar_simulacao(modo, cenario, 0.01, pasta=self.sock, logs=self.logs, espera_fim=20)
        self.addCleanup(erros.close)
        self.addCleanup(self.encerra, proc)
        b = Bomba(self.sock)
        self.addCleanup(b.c.parar)
        return proc, erros, b

    @staticmethod
    def encerra(proc):
        if proc.poll() is None:  # so se o teste falhou no meio: o executor ignora SIGTERM
            proc.kill()
        proc.wait(5)

    def conduz(self, proc, erros, b, prazo=90):
        respondidos = []

        def responde():
            p = b.m.pedido
            if not p or p["id"] in [i for i, _ in respondidos]:
                return
            acao = "encerrar" if p["modo"] == "hold" else "continuar"
            msg = b.m.resposta(acao, p.get("frase") or "")
            if msg and b.c.enviar(msg):
                b.m.marcar_enviada(msg)
                respondidos.append((p["id"], p["modo"]))

        try:
            b.ate(lambda: b.m.terminou, prazo, responde)
        except AssertionError as e:
            raise AssertionError(f"{e}\nexecutor: {J.erro_de_lancamento(proc, erros)}\n" + "\n".join(b.textos()[-30:]))
        return respondidos

    def test_cenario_ok_ate_o_fim(self):
        proc, erros, b = self.lanca("run", "ok")
        respondidos = self.conduz(proc, erros, b)
        self.assertEqual(b.m.codigo, 0, "\n".join(b.textos()[-30:]))
        self.assertEqual([m for _, m in respondidos], ["confirmar", "frase", "hold"])
        self.assertEqual(tuple(b.m.etapas_vistas), J.NOMES_ETAPAS)
        self.assertEqual({e for _, _, e in b.m.estado_etapas()}, {"feita"})
        self.assertEqual((b.m.simulacao, b.m.modo, b.m.pid), ("ok", "run", proc.pid))
        self.assertTrue(any("IDENT FINAL" in t for t in b.textos()))
        # o "tchau" da Conexao libera o executor muito antes do --espera-fim
        self.assertEqual(proc.wait(10), 0)
        b.ate(lambda: b.estados[-1] == "terminado")
        self.assertIsNone(J.sondar(self.sock))
        logs = J.listar_logs(self.logs)
        self.assertEqual([a["executor"] for a in logs], [True])
        self.assertTrue(any("IDENT FINAL" in t for t, _ in J.ler_log(logs[0]["caminho"])))

    def test_check_nao_pede_nada(self):
        proc, erros, b = self.lanca("check", "ok")
        self.assertEqual(self.conduz(proc, erros, b), [])
        self.assertEqual((b.m.codigo, b.m.etapas_vistas), (0, ["verificacao", "identificacao"]))
        self.assertEqual(proc.wait(10), 0)

    def test_segundo_executor_na_mesma_pasta_e_relatado(self):
        proc, erros, b = self.lanca("run", "ok")
        b.ate(lambda: b.m.pedido is not None, 30)
        outro, erros2 = J.lancar_simulacao("run", "ok", 0.01, pasta=self.sock, logs=self.logs, espera_fim=1)
        self.addCleanup(erros2.close)
        self.assertEqual(outro.wait(15), 2)
        self.assertIn("ja existe um executor", J.erro_de_lancamento(outro, erros2))
        self.assertIsNone(J.erro_de_lancamento(proc, erros))
        # desiste na primeira confirmacao: nada e gravado e o executor sai com 0
        b.c.enviar(b.m.resposta("abortar"))
        b.ate(lambda: b.m.terminou, 30)
        self.assertEqual((b.m.codigo, b.m.abortado), (0, True))
        self.assertEqual(proc.wait(10), 0)


if __name__ == "__main__":
    unittest.main()


class NomeDoSsd(unittest.TestCase):
    ORIGINAL = ("Netac NV7000", "23073WJE40000001")

    def disco(self, **k):
        d = {"dev": "0000:77:00.0", "disco": "nvme1n1", "modelo": "INNOGRIT", "serial": "SSD-DRAM-120216-F",
             "firmware": "3.S.J.11", "montado": False}
        d.update(k)
        return d

    def test_situacoes(self):
        s = J.situacao_nome(self.disco(), {})
        self.assertTrue(s["pode"])
        self.assertIn("genérico", s["texto"])
        self.assertFalse(J.situacao_nome(self.disco(montado=True), {})["pode"])
        self.assertFalse(J.situacao_nome(self.disco(firmware="3.F.F.R2"), {})["pode"])
        self.assertFalse(J.situacao_nome(None, {})["pode"])
        feito = J.situacao_nome(self.disco(), {"nome": True, "nome_gravado": ["Meu SSD", "X1"]})
        self.assertTrue(feito["pode"])  # da para trocar de novo
        self.assertTrue(feito["pode_voltar"])
        self.assertIn("Meu SSD", feito["texto"])

    def test_comando(self):
        c = J.comando_root("nome", dev="0000:77:00.0", instalado=True, helper="/h")
        self.assertEqual(c[1:], ["/h", "nome", "--dev", "0000:77:00.0"])
        c = J.comando_root("nome", dev="0000:77:00.0", voltar=True, instalado=True, helper="/h")
        self.assertEqual(c[-1], "--voltar")
        with self.assertRaises(ValueError):
            J.comando_root("smart", dev="0000:77:00.0", voltar=True)
        with self.assertRaises(ValueError):
            J.comando_root("nome", dev="x")


class NomeDigitado(unittest.TestCase):
    def test_validacao(self):
        self.assertEqual(J.nome_digitado(" Netac NV7000 ", "SN1 "), ("Netac NV7000", "SN1"))
        self.assertIsNone(J.nome_digitado("Netác", "SN1"))
        self.assertIsNone(J.nome_digitado("x" * 41, "SN1"))
        self.assertIsNone(J.nome_digitado("ok", ""))
        self.assertEqual(J.erro_do_nome("ok", "SN1"), "")
        self.assertIn("máximo é 20", J.erro_do_nome("ok", "x" * 21))
        self.assertIn("acento", J.erro_do_nome("Netác", "SN1"))
        self.assertIn("Preencha", J.erro_do_nome("", "SN1"))

    def test_comando_com_nome(self):
        c = J.comando_root("executor", modo="run", dev="0000:77:00.0", uid=1000, nome=("Netac NV7000", "SN1"),
                           instalado=True, helper="/h")
        self.assertEqual(c[-4:], ["--modelo", "Netac NV7000", "--serie", "SN1"])
        for k in (dict(acao="executor", modo="check", uid=1000), dict(acao="smart")):
            with self.assertRaises(ValueError):
                J.comando_root(dev="0000:77:00.0", nome=("a", "b"), **k)
        with self.assertRaises(ValueError):
            J.comando_root("nome", dev="0000:77:00.0", nome=("Netác", "b"))
        with self.assertRaises(ValueError):
            J.comando_root("nome", dev="0000:77:00.0", nome=("a", "b"), voltar=True)


class NomesConhecidos(unittest.TestCase):
    def test_lista_valida_e_sugestao(self):
        import nomes_conhecidos as N
        import oem
        for e in N.NOMES:
            self.assertTrue(oem.texto_valido(e["modelo"], oem.MODELO_LEN), e)
            self.assertIn(e["confianca"], ("confirmado", "provavel"))
            self.assertTrue(e["fontes"])
            if e.get("exemplo_serie"):
                self.assertLessEqual(len(e["exemplo_serie"]), oem.SN_LEN)
        e = N.sugestao("Netac NV7000", 2000398934016)
        self.assertEqual(e["modelo"], "Netac NVMe SSD 2TB")
        self.assertIsNone(N.sugestao("Marca Desconhecida", 2000398934016))
        self.assertIsNone(N.sugestao("Netac NV7000", 500107862016))  # outra capacidade
        dois = [dict(N.NOMES[0]), dict(N.NOMES[0], capacidade_gb=1000, modelo="Netac NVMe SSD 1TB")]
        self.assertIsNone(N.sugestao("Netac NV7000", None, dois))  # empate: nao escolhe
        self.assertEqual(N.sugestao("Netac NV7000", 1000204886016, dois)["modelo"], "Netac NVMe SSD 1TB")


class SsdsDesteComputador(unittest.TestCase):
    def test_le_modelos_e_ignora_o_generico(self):
        import nomes_conhecidos as N
        raiz = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, raiz, True)

        def ctrl(nome, modelo, fw, setores):
            d = os.path.join(raiz, "class", "nvme", nome)
            os.makedirs(os.path.join(d, nome + "n1"))
            for arq, v in (("model", modelo + "   \n"), ("firmware_rev", fw), ("serial", "NAO-COPIAR"),
                           (os.path.join(nome + "n1", "size"), str(setores))):
                with open(os.path.join(d, arq), "w") as f:
                    f.write(v)
        ctrl("nvme0", "Netac NVMe SSD 2TB", "3.S.J.11", 3907029168)
        ctrl("nvme1", "INNOGRIT", "3.S.J.11", 3907029168)
        achados = N.ssds_deste_computador(raiz)
        self.assertEqual([e["modelo"] for e in achados], ["Netac NVMe SSD 2TB"])
        self.assertEqual(achados[0]["capacidade_gb"], 2000)
        self.assertNotIn("NAO-COPIAR", str(achados))
        self.assertIn("Neste computador", N.rotulo(achados[0]))
        self.assertEqual(N.ssds_deste_computador(os.path.join(raiz, "nada")), [])


class Jumper(unittest.TestCase):
    """Quando o aplicativo orienta o jumper do ROM mode (o caso do SSD com firmware travado)."""
    DEV = "0000:77:00.0"

    def setUp(self):
        self.pasta = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.pasta)
        self.e = J.Estado(os.path.join(self.pasta, "estado.json"))

    def dev(self, **kw):
        d = {"endereco": self.DEV, "id": "1dbe:5236", "rom_mode": False, "travado": False}
        d.update(kw)
        return d

    def gatilho(self, devs):
        g = J.gatilho_jumper(devs, self.e)
        return g and g["id"]

    def test_nada_sem_motivo(self):
        self.assertIsNone(self.gatilho([self.dev(rom_mode=True, id=J.ID_ROM)]))
        self.assertIsNone(self.gatilho([self.dev()]))

    def test_ciclo_completo_do_jumper(self):
        self.assertEqual(self.gatilho([self.dev(travado=True)]), "travado")
        self.e.viu_travado(self.DEV)
        rom = [self.dev(rom_mode=True, id=J.ID_ROM)]
        self.assertEqual(self.gatilho(rom), "com_jumper")
        self.e.gravacao_terminou(self.DEV)
        self.assertEqual(self.gatilho(rom), "tirar")        # antes do corte: tirar o jumper
        self.e.marca_pos("cortou")
        self.assertEqual(self.gatilho(rom), "voltou_rom")   # voltou em ROM: jumper esquecido
        self.assertFalse(J.jumper_resolvido(rom, self.e))
        ok = [self.dev(id="1dbe:5236")]
        self.assertIsNone(self.gatilho(ok))
        self.assertTrue(J.jumper_resolvido(ok, self.e))
        self.e.esquece_jumper()
        self.assertIsNone(self.e["jumper"])

    def test_travado_tem_prioridade(self):
        self.e.gravacao_terminou(self.DEV)
        self.e.marca_pos("cortou")
        self.assertEqual(self.gatilho([self.dev(travado=True)]), "travado")

    def test_sem_jumper_nao_manda_tirar(self):
        self.e.gravacao_terminou(self.DEV)
        self.assertIsNone(self.gatilho([self.dev(rom_mode=True, id=J.ID_ROM)]))
        self.e.marca_pos("cortou")
        g = J.gatilho_jumper([self.dev(rom_mode=True, id=J.ID_ROM)], self.e)
        self.assertEqual(g["id"], "voltou_rom")
        self.assertIn("corte de energia", g["texto"])

    def test_sumiu_so_antes_da_gravacao(self):
        self.assertEqual(self.gatilho([]), "sumiu")
        self.e.gravacao_terminou(self.DEV)
        self.assertIsNone(self.gatilho([]))

    def test_estado_guarda_o_jumper(self):
        self.assertTrue(self.e.viu_travado(self.DEV))
        quando = self.e["jumper"]["quando"]
        self.e.viu_travado(self.DEV)  # de novo: nao regrava
        self.assertEqual(self.e["jumper"]["quando"], quando)
        e2 = J.Estado.carregar(self.e.caminho)
        self.assertEqual(e2["jumper"]["dev"], self.DEV)
        with open(self.e.caminho, "w") as f:
            json.dump({"jumper": "lixo"}, f)
        self.assertIsNone(J.Estado.carregar(self.e.caminho)["jumper"])

    def test_textos_e_ilustracao(self):
        self.assertEqual(len(J.JUMPER_PASSOS), 5)
        self.assertIn("TIRE o jumper", J.JUMPER_PASSOS[-1])
        self.assertIn("GND", J.JUMPER_RISCO)
        self.assertIn("jumper.svg", J.ILUSTRACAO)
        self.assertTrue(os.path.isfile(os.path.join(J.ILUSTRACOES, "jumper.svg")))

    def test_mensagens_de_travado_apontam_o_jumper(self):
        import diagnostico as D
        self.assertIn("jumper", D.TRAVADO)
        self.assertIn("jumper", J.DESFECHOS["check_travado"][1])


class TutorialGuiado(unittest.TestCase):
    def test_passos_coerentes(self):
        ids = [p["id"] for p in J.TUTORIAL_PASSOS]
        self.assertEqual(len(ids), len(set(ids)))
        itens = [i for p in J.TUTORIAL_PASSOS for i, _ in p.get("itens", ())]
        self.assertEqual(len(itens), len(set(itens)))
        for p in J.TUTORIAL_PASSOS:
            for _, destino in p.get("escolhas", ()):
                self.assertIsNotNone(J.passo_tutorial(destino), destino)
            if p.get("ramo") and p.get("segue"):
                self.assertIsNotNone(J.passo_tutorial(p["segue"]))
            if p.get("figura"):
                self.assertIn(p["figura"], J.ILUSTRACAO)
            if p.get("ir"):
                self.assertIn(p["ir"][0], ("inicio", "diagnostico", "preparacao", "recuperacao", "pos", "registros"))

    def test_navegacao(self):
        seq = J.TUTORIAL_SEQUENCIA
        self.assertEqual(J.tutorial_vizinhos(seq[0]), (None, seq[1]))
        self.assertEqual(J.tutorial_vizinhos(seq[-1]), (seq[-2], None))
        self.assertEqual(J.tutorial_vizinhos("travado"), ("diagnostico", "jumper"))
        self.assertEqual(J.tutorial_vizinhos("jumper"), ("diagnostico", "preparar"))
        self.assertEqual(J.tutorial_vizinhos("saudavel"), ("diagnostico", None))
        self.assertIn("corte", seq)
        self.assertTrue(any("TIRE o jumper" in t for _, t in J.passo_tutorial("jumper")["itens"]))

    def test_caso_detectado_e_progresso(self):
        self.assertEqual(J.tutorial_caso([]), "sumiu")
        self.assertEqual(J.tutorial_caso([{"travado": True}]), "travado")
        self.assertEqual(J.tutorial_caso([{"rom_mode": True}]), "rom")
        self.assertEqual(J.tutorial_caso([{"rom_mode": False}]), "saudavel")
        feitos, total = J.tutorial_progresso(["a1", "j1", "xx"])
        self.assertEqual(feitos, 1)  # j1 e de um caso especial: nao conta
        self.assertGreater(total, 10)


class VelocidadeNoRegistro(unittest.TestCase):
    def test_le_e_resume(self):
        linhas = ["  Data LOST: 0.00 Byte", "ETAPA medindo a velocidade (fio)",
                  "VELOCIDADE seq_leitura 6912.4 MB/s 6592 IOPS | Sequencial 1 MiB, fila 8 — leitura",
                  "VELOCIDADE rnd32_leitura 2100.0 MB/s 512695 IOPS | Aleatório 4 KiB, fila 32 — leitura",
                  "VELOCIDADE seq_escrita falhou: erro"]
        m = J.velocidades(linhas)
        self.assertEqual([c for c, *_ in m], ["seq_leitura", "rnd32_leitura"])
        t = J.texto_velocidades(m)
        self.assertIn("6.912 MB/s", t)
        self.assertIn("96% dos 7.200 MB/s da ficha", t)
        self.assertIn("512.695 IOPS", t)
        self.assertEqual(J.classifica_f3(linhas[2]), "ok")
        self.assertEqual(J.etapa_f3(linhas), "medindo a velocidade (fio)")


class AndamentoDoTeste(unittest.TestCase):
    def test_fases_e_fracao(self):
        base = ["MODO rapido", "ETAPA apagando: x", "ETAPA formatando", "ETAPA escrevendo (f3write)",
                "  Free space: 1.79 TB"]
        self.assertIsNone(J.progresso_f3([])["fase"])
        p = J.progresso_f3(base[:2])
        self.assertEqual(p["fase"], "preparar")
        p = J.progresso_f3(base + [f"  Creating file {n}.h2w ... OK!" for n in range(1, 51)])
        self.assertEqual(p["fase"], "gravar")
        self.assertIn("50 de 100 GB", p["texto"])
        self.assertAlmostEqual(p["fracao"], 0.04 + 0.43 / 2)
        p = J.progresso_f3(base + ["ETAPA lendo (f3read)", "  Validating file 100.h2w ... 1/0/0/0",
                                   "ETAPA medindo a velocidade (fio)",
                                   "VELOCIDADE seq_escrita 10.0 MB/s 1 IOPS | x"])
        self.assertEqual(p["fase"], "velocidade")
        self.assertIn("1 de 6", p["texto"])
        self.assertEqual(J.progresso_f3(base + ["RESULTADO APROVADO: Data LOST: 0"])["fracao"], 1.0)

    def test_completo_usa_o_espaco_livre(self):
        p = J.progresso_f3(["MODO completo", "ETAPA escrevendo (f3write)", "  Free space: 1.79 TB",
                            "  Creating file 1.h2w ... OK!"])
        self.assertIn("de 1833 GB", p["texto"])

    def test_grafico_tem_todas_as_chaves(self):
        chaves = {c for _t, a, b in J.GRAFICO_VELOCIDADE for c in (a, b)}
        self.assertEqual(chaves, set(J.VELOCIDADE_CHAVES))
        import acoes_root as A
        self.assertEqual(tuple(v[0] for v in A.VELOCIDADE), J.VELOCIDADE_CHAVES)


class SoVelocidade(unittest.TestCase):
    def test_fases_e_fim(self):
        base = ["MODO velocidade", "ETAPA apagando: x", "ETAPA formatando"]
        p = J.progresso_f3(base)
        self.assertEqual((p["fase"], p["modo"]), ("preparar", "velocidade"))
        self.assertAlmostEqual(p["fracao"], 0.05)
        p = J.progresso_f3(base + ["ETAPA medindo a velocidade (fio)",
                                   "VELOCIDADE seq_escrita 10.0 MB/s 1 IOPS | x",
                                   "VELOCIDADE seq_leitura 10.0 MB/s 1 IOPS | x", "VELOCIDADE rnd32_escrita falhou: y"])
        self.assertEqual(p["fase"], "velocidade")
        self.assertAlmostEqual(p["fracao"], 0.1 + 0.9 / 2)
        fim = base + ["RESULTADO VELOCIDADE: 6 de 6 medidas"]
        self.assertEqual(J.progresso_f3(fim)["fase"], "fim")
        self.assertEqual(J.progresso_f3(fim)["texto"], "Medição concluída")
        self.assertEqual(J.classifica_f3("RESULTADO VELOCIDADE: 6 de 6 medidas"), "ok")
        self.assertEqual([c for c, _t, _p in J.fases_f3("velocidade")], ["preparar", "velocidade"])

    def test_nao_vira_resultado_do_teste_de_dados(self):
        self.assertIsNone(J.resultado_f3(["MODO velocidade", "RESULTADO VELOCIDADE: 6 de 6 medidas"]))

    def test_comando_aceita_o_modo(self):
        cmd = J.comando_root("f3", dev="0000:01:00.0", modo="velocidade", confirmar="nvme1n1", uid=1000,
                             instalado=False)
        self.assertEqual(cmd[cmd.index("--modo") + 1], "velocidade")
        import acoes_root as A
        self.assertEqual(J.MODOS_F3, A.MODOS_F3)

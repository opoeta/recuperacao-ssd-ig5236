"""Testa tools/acoes_usuario.py sem internet e sem mexer no firmware de verdade."""
import contextlib, io, json, os, shutil, sys, tempfile, unittest
from unittest import mock

RAIZ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(RAIZ, "tools"))
import acoes_usuario as U

with open(os.path.join(RAIZ, "firmware", "pacote-3SJ11.json")) as f:
    PK = json.load(f)
FW_REAL = os.path.join(RAIZ, "firmware", PK["pasta"])
TEM_FW = all(os.path.isfile(os.path.join(FW_REAL, PK[c]["arquivo"])) for c in ("loader", "programmer", "rdisk"))


class UnrarFalso:
    """Faz o papel do unrar: 'extrai' os 3 .fw (verdadeiros, ou com um estragado)."""

    def __init__(self, estraga=None):
        self.estraga, self.chamados = estraga, []

    def __call__(self, args, timeout=600, cwd=None):
        self.chamados.append(args)
        destino = args[-1]
        for c in ("loader", "programmer", "rdisk"):
            saida = os.path.join(destino, "netac_3.S.J.11_external", PK["pasta"], PK[c]["arquivo"])
            os.makedirs(os.path.dirname(saida), exist_ok=True)
            if c == self.estraga:
                open(saida, "wb").close()
            else:
                shutil.copyfile(os.path.join(FW_REAL, PK[c]["arquivo"]), saida)
        return 0, ""


class Resposta:
    def __init__(self, dados):
        self.b, self.headers = io.BytesIO(dados), {"Content-Length": str(len(dados))}

    def read(self, n=-1):
        return self.b.read(n)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ig5236-usuario-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        fw = os.path.join(self.tmp, "firmware")
        os.makedirs(fw)
        shutil.copy(os.path.join(RAIZ, "firmware", "pacote-3SJ11.json"), fw)
        vazio = os.path.join(self.tmp, "embutido")
        os.makedirs(vazio)
        p = mock.patch.object(U.caminhos, "PACOTE", os.path.join(fw, "pacote-3SJ11.json"))
        p.start()
        self.addCleanup(p.stop)
        for nome, valor in (("FW_DIR", fw), ("FW_EMBUTIDO", vazio), ("PACOTE", os.path.join(fw, "pacote-3SJ11.json")),
                            ("LOGS", os.path.join(self.tmp, "logs"))):
            p = mock.patch.object(U, nome, valor)
            p.start()
            self.addCleanup(p.stop)
        self.rar = os.path.join(self.tmp, "pacote.rar")
        with open(self.rar, "wb") as f:
            f.write(b"Rar!\x1a\x07\x01\x00" + b"\0" * 100)
        self.quieto = contextlib.redirect_stdout(io.StringIO())
        self.quieto.__enter__()
        self.addCleanup(self.quieto.__exit__, None, None, None)


@unittest.skipUnless(TEM_FW, "sem os .fw em firmware/ para comparar")
class Firmware(Base):
    def test_importa_e_confere(self):
        with mock.patch.object(U.shutil, "which", lambda n: "/usr/bin/unrar"):
            r = U.importar_firmware(self.rar, UnrarFalso())
        self.assertTrue(all(a["ok"] for a in r["arquivos"]))
        final = os.path.join(U.FW_DIR, PK["pasta"], PK["loader"]["arquivo"])
        self.assertEqual(os.stat(final).st_mode & 0o777, 0o444)

    def test_arquivo_estragado_nao_e_copiado(self):
        with mock.patch.object(U.shutil, "which", lambda n: "/usr/bin/unrar"), \
                self.assertRaisesRegex(U.Falha, "rdisk do pacote não confere"):
            U.importar_firmware(self.rar, UnrarFalso(estraga="rdisk"))
        self.assertFalse(os.path.exists(os.path.join(U.FW_DIR, PK["pasta"], PK["loader"]["arquivo"])))

    def test_pagina_de_erro_no_lugar_do_rar(self):
        html = b"<html>Temporary problems with downloading files</html>"
        abrir = lambda req, timeout: Resposta(html)
        with self.assertRaisesRegex(U.Falha, "página de erro"):
            U.baixar_firmware(abrir, UnrarFalso())

    def test_download_completo(self):
        with open(self.rar, "rb") as f:
            dados = f.read()
        pedidos = []

        def abrir(req, timeout):
            pedidos.append(req)
            return Resposta(dados)
        with mock.patch.object(U.shutil, "which", lambda n: "/usr/bin/unrar"):
            r = U.baixar_firmware(abrir, UnrarFalso())
        self.assertIn("baixado", r["mensagem"])
        self.assertEqual(pedidos[1].get_header("Referer"), U.PAGINA_FW)  # como um navegador

    def test_sem_internet(self):
        def abrir(req, timeout):
            raise OSError("Network is unreachable")
        with self.assertRaisesRegex(U.Falha, "sem internet"):
            U.baixar_firmware(abrir, UnrarFalso())

    def test_firmware_embutido_vale(self):
        with mock.patch.object(U, "FW_EMBUTIDO", os.path.join(RAIZ, "firmware")):
            r = U.verificar_firmware()
        self.assertTrue(r["embutido"])

    def test_verificar_sem_arquivos(self):
        with self.assertRaisesRegex(U.Falha, "faltando"):
            U.verificar_firmware()


class Linha(Base):
    def test_ultima_linha_json(self):
        saida = io.StringIO()
        with contextlib.redirect_stdout(saida):
            cod = U.main(["verificar-firmware"])
        r = json.loads(saida.getvalue().strip().splitlines()[-1])
        self.assertEqual((cod, r["ok"], len(r["arquivos"])), (1, False, 3))

    def test_relatorio_sem_ssd(self):
        saida = io.StringIO()
        with contextlib.redirect_stdout(saida), mock.patch("diagnostico.dispositivos", lambda *a: []):
            cod = U.main(["relatorio-pos"])
        r = json.loads(saida.getvalue().strip().splitlines()[-1])
        self.assertEqual((cod, r["sucesso"]), (0, False))
        self.assertTrue(os.path.isfile(r["arquivo"]))


if __name__ == "__main__":
    unittest.main()

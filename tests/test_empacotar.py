"""Gera o .deb numa pasta temporaria e confere o conteudo (sem instalar nada)."""
import json, os, shutil, subprocess, sys, tempfile, unittest

RAIZ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(RAIZ, "tools"))
import caminhos, empacotar

PRONTO = os.path.isdir(os.path.join(caminhos.UPSTREAM, ".git")) and shutil.which("dpkg-deb")


@unittest.skipUnless(PRONTO, "precisa do upstream baixado e do dpkg-deb")
class Pacote(unittest.TestCase):
    def gera(self, com_firmware):
        saida = tempfile.mkdtemp(prefix="ig5236-dist-")
        self.addCleanup(shutil.rmtree, saida, True)
        r = empacotar.gerar(com_firmware, saida, versao="1.0.0")
        x = os.path.join(saida, "x")
        subprocess.run(["dpkg-deb", "-x", r["arquivo"], x], check=True)
        lista = subprocess.run(["dpkg-deb", "-c", r["arquivo"]], check=True, capture_output=True, text=True).stdout
        return r, x, lista

    def test_sem_firmware_pode_ser_distribuido(self):
        r, x, lista = self.gera(False)
        self.assertFalse(r["firmware"])
        self.assertNotIn(".fw", lista)
        self.assertNotIn("empacotar.py", lista)
        raiz = lista.splitlines()[0].split()
        self.assertEqual((raiz[0], raiz[1]), ("drwxr-xr-x", "root/root"))  # nunca mexer na permissao de /
        self.assertTrue(all(l.split()[1] == "root/root" for l in lista.splitlines()))
        lib = os.path.join(x, "usr/lib/ig5236")
        self.assertTrue(os.path.isfile(os.path.join(lib, "INSTALADO")))
        man = os.path.join(lib, "vendor", "manifesto-upstream.json")
        self.assertIsNone(caminhos.confere_manifesto(os.path.join(lib, "vendor/netac-nv7000-recovery"), man))
        with open(os.path.join(x, "usr/share/polkit-1/actions", empacotar.APP_ID + ".policy")) as f:
            self.assertIn("/usr/lib/ig5236/ig5236-root", f.read())
        # o codigo instalado se reconhece como instalado
        r2 = subprocess.run([sys.executable, "-B", "-I", "-c",
                             "import sys; sys.path.insert(0, sys.argv[1]); import caminhos; print(caminhos.INSTALADO)",
                             os.path.join(lib, "tools")], capture_output=True, text=True)
        self.assertEqual(r2.stdout.strip(), "True")

    @unittest.skipUnless(caminhos.fw_embutido_ok(), "sem firmware em firmware/")
    def test_com_firmware_leva_os_tres_arquivos_conferidos(self):
        r, x, lista = self.gera(True)
        self.assertTrue(r["firmware"])
        self.assertTrue(r["arquivo"].endswith("-com-firmware.deb"))
        dados, rel = caminhos.le_fw(os.path.join(x, "usr/lib/ig5236/firmware"))
        self.assertIsNotNone(dados, rel)


if __name__ == "__main__":
    unittest.main()

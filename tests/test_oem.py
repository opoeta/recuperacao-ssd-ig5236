import contextlib, io, os, sys, unittest

AQUI = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(AQUI), "tools"))
sys.path.insert(0, AQUI)
import oem
import acoes_root as A
from test_acoes_root import Base, DEV

MPINFO = bytearray(4096)
MPINFO[:4] = b"INMW"
MPINFO[0x1C:0x1C + 16] = b"23073WJE40000001"
MPINFO[0x30:0x30 + 12] = b"Netac NV7000"


NOME = ("Netac NVMe SSD 2TB", "RN202303072TXXXXXX")


def bloco(modelo="INNOGRIT", serie="SSD-DRAM-120216-F"):
    cfg = bytearray(os.urandom(4096))
    return oem.aplica(cfg, modelo, serie)


class SsdFalso:
    """Imita o controlador: guarda o bloco, responde ao Identify com os campos do bloco."""

    def __init__(self, cfg, fw="3.S.J.11", st_gravar=0, ignora_gravacao=False):
        self.cfg, self.fw, self.st_gravar, self.ignora = bytearray(cfg), fw, st_gravar, ignora_gravacao
        self.gravacoes, self.reinicios, self.abertos = [], 0, []
        self.ident_fixa = None

    def __call__(self, caminho):
        self.abertos.append(caminho)
        return self

    def fechar(self):
        pass

    def identidade(self):
        if self.ident_fixa:
            return self.ident_fixa
        m, s = oem.campos(self.cfg)
        return m, s, self.fw

    def ler_config(self):
        return 0, bytearray(self.cfg)

    def gravar_config(self, cfg):
        self.gravacoes.append(bytes(cfg))
        if self.st_gravar == 0 and not self.ignora:
            self.cfg = bytearray(cfg)
        return self.st_gravar

    def reiniciar(self):
        self.reinicios += 1


class Campos(unittest.TestCase):
    def test_textos_do_mpinfo(self):
        self.assertEqual(oem.textos_mpinfo(bytes(MPINFO)), ("Netac NV7000", "23073WJE40000001"))
        self.assertIsNone(oem.textos_mpinfo(b"XXXX" + bytes(MPINFO[4:])))
        self.assertIsNone(oem.textos_mpinfo(bytes(MPINFO[:100])))
        ruim = bytearray(MPINFO)
        ruim[0x30] = 0x07
        self.assertIsNone(oem.textos_mpinfo(bytes(ruim)))

    def test_aplica_so_mexe_nos_campos(self):
        cfg = bytearray(os.urandom(4096))
        novo = oem.aplica(cfg, "Netac NV7000", "23073WJE40000001")
        self.assertEqual(oem.campos(novo), ("Netac NV7000", "23073WJE40000001"))
        fora = [i for i in range(4096) if novo[i] != cfg[i] and not (0x410 <= i < 0x424 or 0x430 <= i < 0x458)]
        self.assertEqual(fora, [])
        for m, s in (("", "x"), ("x" * 41, "x"), ("ok", "x" * 21), ("ok", "é")):
            with self.assertRaises(ValueError):
                oem.aplica(cfg, m, s)


class AcaoNome(Base):
    def prepara(self, ssd, mpinfo=True, **k):
        arv = self.arvore(did="5236")
        ac, prog = self.acoes(arv, **k)
        ac.nvme = ssd
        if mpinfo:
            os.makedirs(ac.fw_root, exist_ok=True)
            with open(os.path.join(ac.fw_root, oem.MPINFO), "wb") as f:
                f.write(bytes(MPINFO))
        return ac, prog

    def roda(self, ac, **k):
        if not k.get("voltar") and "modelo" not in k and not k.pop("sem_nome", False):
            k.update(modelo=NOME[0], serie=NOME[1])
        with contextlib.redirect_stdout(io.StringIO()):
            return ac.nome(DEV, **k)

    def test_grava_confere_reinicia_e_guarda_copia(self):
        antes = bloco()
        ssd = SsdFalso(antes)
        ac, _ = self.prepara(ssd)
        r = self.roda(ac)
        self.assertTrue(r["mudou"])
        self.assertEqual(oem.campos(ssd.cfg), NOME)
        self.assertEqual(ssd.reinicios, 1)
        self.assertTrue(ssd.abertos[0].endswith("/nvme0"))
        with open(r["backup"], "rb") as f:
            self.assertEqual(f.read(), bytes(antes))
        self.assertEqual(os.stat(r["backup"]).st_mode & 0o777, 0o600)
        # de novo: ja esta com o nome, nada e gravado
        self.assertFalse(self.roda(ac)["mudou"])
        self.assertEqual(len(ssd.gravacoes), 1)
        # voltar: regrava a copia, byte a byte
        r = self.roda(ac, voltar=True)
        self.assertTrue(r["mudou"])
        self.assertEqual(bytes(ssd.cfg), bytes(antes))

    def test_campos_vazios_como_a_recuperacao_grava(self):
        antes = bytearray(os.urandom(4096))
        antes[0x410:0x424] = bytes(20)
        antes[0x430:0x458] = bytes(40)
        ssd = SsdFalso(antes)
        ssd.ident_fixa = ("INNOGRIT", "SSD-DRAM-120216-F", "3.S.J.11")  # o padrao do firmware
        ac, _ = self.prepara(ssd)
        self.assertTrue(self.roda(ac)["mudou"])
        self.assertEqual(oem.campos(ssd.cfg), NOME)
        self.roda(ac, voltar=True)  # volta mesmo com o Identify ainda mostrando o nome antigo
        self.assertEqual(bytes(ssd.cfg), bytes(antes))

    def test_recusas_sem_gravar(self):
        ssd = SsdFalso(bloco(), fw="3.F.F.R2")
        ac, _ = self.prepara(ssd)
        with self.assertRaisesRegex(A.Recusa, "firmware"):
            self.roda(ac)
        self.assertEqual(ssd.gravacoes, [])
        # o bloco nao tem o nome atual nos lugares esperados
        ssd = SsdFalso(bloco())
        ssd.ident_fixa = ("INNOGRIT", "OUTRA-SERIE", "3.S.J.11")
        ac, _ = self.prepara(ssd)
        with self.assertRaisesRegex(A.Recusa, "lugares esperados"):
            self.roda(ac)
        self.assertEqual(ssd.gravacoes, [])
        # sem nome escolhido
        ssd = SsdFalso(bloco())
        ac, _ = self.prepara(ssd, mpinfo=False)
        with self.assertRaisesRegex(A.Recusa, "Escolha o modelo"):
            self.roda(ac, sem_nome=True)
        # recuperacao rodando
        ssd = SsdFalso(bloco())
        ac, _ = self.prepara(ssd, ativo=True)
        with self.assertRaisesRegex(A.Recusa, "rodando"):
            self.roda(ac)
        self.assertEqual(ssd.gravacoes, [])
        # voltar sem copia
        ac, _ = self.prepara(SsdFalso(bloco()))
        with self.assertRaisesRegex(A.Recusa, "cópia"):
            self.roda(ac, voltar=True)

    def test_rom_mode_e_montado_recusam(self):
        arv = self.arvore(did="5636")
        ac, _ = self.acoes(arv)
        ac.nvme = SsdFalso(bloco())
        with self.assertRaisesRegex(A.Recusa, "ROM mode"):
            self.roda(ac)
        arv = self.arvore(did="5236", montado=True)
        ac, _ = self.acoes(arv)
        ssd = SsdFalso(bloco())
        ac.nvme = ssd
        with self.assertRaisesRegex(A.Recusa, "MONTADAS"):
            self.roda(ac)
        self.assertEqual(ssd.gravacoes, [])

    def test_gravacao_recusada_ou_sem_efeito(self):
        ssd = SsdFalso(bloco(), st_gravar=0x4002)
        ac, _ = self.prepara(ssd)
        with self.assertRaisesRegex(A.Recusa, "recusou"):
            self.roda(ac)
        ssd = SsdFalso(bloco(), ignora_gravacao=True)
        ac, _ = self.prepara(ssd)
        with self.assertRaisesRegex(A.Recusa, "não bateu"):
            self.roda(ac)
        self.assertEqual(ssd.reinicios, 0)


if __name__ == "__main__":
    unittest.main()


class NomeEscolhido(AcaoNome):
    def test_grava_o_nome_escolhido(self):
        ssd = SsdFalso(bloco())
        ac, _ = self.prepara(ssd, mpinfo=False)  # sem o de fabrica: o escolhido basta
        r = self.roda(ac, modelo="Meu SSD 2TB", serie="ABC123")
        self.assertEqual(oem.campos(ssd.cfg), ("Meu SSD 2TB", "ABC123"))
        self.assertTrue(r["mudou"])

    def test_recusa_nome_invalido_e_mistura_com_voltar(self):
        ssd = SsdFalso(bloco())
        ac, _ = self.prepara(ssd)
        for m, s in (("Netác", "1"), ("x" * 41, "1"), ("ok", None)):
            with self.assertRaisesRegex(A.Recusa, "inválido"):
                self.roda(ac, modelo=m, serie=s)
        with self.assertRaisesRegex(A.Recusa, "OU"):
            self.roda(ac, voltar=True, modelo="a", serie="b")
        self.assertEqual(ssd.gravacoes, [])

    def test_executor_leva_o_nome_so_no_run(self):
        ac, prog = self.prepara(SsdFalso(bloco()))
        with self.assertRaisesRegex(A.Recusa, "só vai junto"):
            ac.executor("check", DEV, 1000, "a", "b")

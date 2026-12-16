"""Testa a conferencia de CID (NvmeCid) contra o netac_pipeline REAL do vendor/, com um controlador
simulado na memoria. Sem o vendor/ baixado, estes testes sao pulados."""
import contextlib, importlib.util, io, os, struct, sys, unittest
from unittest import mock

RAIZ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOOLS = os.path.join(RAIZ, "tools")
PIPELINE = os.path.join(RAIZ, "vendor", "netac-nv7000-recovery", "tools", "recovery", "netac_pipeline.py")


def carrega():
    """Importa o netac_pipeline real e o guided_flash por cima dele (o outro teste troca o modulo)."""
    spec = importlib.util.spec_from_file_location("netac_pipeline", PIPELINE)
    P = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(P)
    sys.modules["netac_pipeline"] = P
    sys.modules.pop("guided_flash", None)
    if TOOLS not in sys.path:
        sys.path.insert(0, TOOLS)
    import guided_flash as g
    return P, g


class Controlador:
    """BAR0 + memoria de DMA. Cada comando recebido vai para 'recebidos'. Opcodes em 'automatico'
    sao respondidos na hora; 'reter' diz quantas vezes um opcode fica sem resposta antes disso;
    'cid_trocado' responde com um CID errado. Os outros ficam em 'retidos', para o teste responder."""

    def __init__(self, P, automatico=None, reter=None, cid_trocado=False):
        self.P, self.mem, self.cc = P, bytearray(P.MEM_SIZE), 0
        self.automatico, self.reter = automatico or {}, dict(reter or {})
        self.cid_trocado = cid_trocado
        self.recebidos, self.escritas_cc = [], 0
        self._reset()

    def _reset(self):
        self.sq_head, self.cq_tail, self.fase = 0, 0, 1
        self.retidos = []

    # interface do backend VfioCdev usada pelo Nvme
    def rd64(self, off): return 0          # CAP: DSTRD = 0
    def rd32(self, off): return (self.cc & 1) if off == self.P.REG_CSTS else (self.cc if off == self.P.REG_CC else 0)
    def wr64(self, off, v): pass
    def dev_addr(self, off): return self.P.IOVA_BASE + off
    def write_mem(self, off, d): self.mem[off:off + len(d)] = d
    def read_mem(self, off, n): return bytes(self.mem[off:off + n])
    def zero_mem(self, off, n): self.mem[off:off + n] = bytes(n)

    def wr32(self, off, v):
        if off == self.P.REG_CC:
            self.escritas_cc += 1
            if (self.cc & 1) and not (v & 1):
                self._reset()  # CC.EN 1 -> 0: o controlador descarta as filas
            self.cc = v
        elif off == self.P.SQ0TDBL:
            while self.sq_head != v:
                dw0 = struct.unpack_from("<I", self.mem, self.P.ASQ_OFF + self.sq_head * 64)[0]
                self.sq_head = (self.sq_head + 1) % self.P.QSIZE
                op, cid = dw0 & 0xFF, dw0 >> 16
                self.recebidos.append(op)
                if self.reter.get(op, 0) > 0:
                    self.reter[op] -= 1
                    self.retidos.append(cid)
                elif op in self.automatico:
                    self.responde(cid ^ 0x100 if self.cid_trocado else cid, self.automatico[op])
                else:
                    self.retidos.append(cid)

    def responde(self, cid, status=0, dw0=0):
        base = self.P.ACQ_OFF + self.cq_tail * 16
        struct.pack_into("<IIII", self.mem, base, dw0, 0, self.sq_head, cid | (self.fase << 16) | (status << 17))
        self.cq_tail = (self.cq_tail + 1) % self.P.QSIZE
        if self.cq_tail == 0:
            self.fase ^= 1


@unittest.skipUnless(os.path.isfile(PIPELINE), "vendor/netac-nv7000-recovery ausente (rode scripts/linux/01)")
class FilaCid(unittest.TestCase):
    def setUp(self):
        self.P, self.g = carrega()
        self.saida = contextlib.redirect_stdout(io.StringIO())
        self.saida.__enter__()

    def tearDown(self):
        self.saida.__exit__(None, None, None)
        for m in ("guided_flash", "netac_pipeline"):
            sys.modules.pop(m, None)

    def novo(self, classe, **k):
        c = Controlador(self.P, **k)
        nv = classe(c)
        nv.enable(timeout=1)
        return c, nv

    def atrasada(self, classe):
        """Identify estoura o tempo; a resposta (com erro) chega depois; em seguida vai um mpinfo."""
        c, nv = self.novo(classe, automatico={0xF2: 0})
        self.assertIsNone(nv.admin(0x06, cdw10=1, nsid=0, timeout=0.05))
        c.responde(c.retidos.pop(0), status=0x2)  # resposta atrasada do Identify, com erro
        return c, nv.admin(0xF2, cdw10=0x400, timeout=0.05)

    def test_upstream_confunde_a_resposta_atrasada(self):
        # Reproduz o defeito: o mpinfo recebe o status do Identify atrasado.
        _, st = self.atrasada(self.P.Nvme)
        self.assertEqual(st, 0x2)

    def test_resposta_atrasada_e_descartada(self):
        c, st = self.atrasada(self.g.NvmeCid)
        self.assertEqual(st, 0)
        self.assertEqual(c.recebidos, [0x06, 0xF2])

    def test_sem_resposta_nada_novo_e_enviado_ate_o_enable(self):
        c, nv = self.novo(self.g.NvmeCid, automatico={0xF2: 0})
        self.assertIsNone(nv.admin(0x06, cdw10=1, nsid=0, timeout=0.05))
        self.assertIsNone(nv.admin(0xF2, timeout=0.05))
        self.assertEqual(c.recebidos, [0x06])  # o mpinfo nao chegou ao controlador
        nv.enable(timeout=1)
        self.assertEqual(nv.admin(0xF2, timeout=0.05), 0)
        self.assertEqual(c.recebidos, [0x06, 0xF2])

    def test_cid_errado_durante_a_espera_e_falha(self):
        # Firmware que nao devolve o CID: o upstream aceitaria; aqui o comando falha na hora.
        c, nv = self.novo(self.P.Nvme, automatico={0xF2: 0}, cid_trocado=True)
        self.assertEqual(nv.admin(0xF2, timeout=0.05), 0)
        c, nv = self.novo(self.g.NvmeCid, automatico={0xF2: 0}, cid_trocado=True)
        self.assertIsNone(nv.admin(0xF2, timeout=5))
        self.assertIsNone(nv.admin(0xF2, timeout=0.05))  # fila presa ate o enable
        self.assertEqual(c.recebidos, [0xF2])

    def test_resposta_sem_comando_pendente_e_falha(self):
        c, nv = self.novo(self.g.NvmeCid, automatico={0xF2: 0})
        c.responde(999)  # conclusao que ninguem pediu
        self.assertIsNone(nv.admin(0xF2, timeout=0.05))
        self.assertEqual(c.recebidos, [])

    def test_fila_nunca_escreve_no_cc(self):
        c, nv = self.novo(self.g.NvmeCid, automatico={0xF2: 0})
        antes = c.escritas_cc
        nv.admin(0x06, timeout=0.05)            # sem resposta
        nv.admin(0xF2, timeout=0.05)            # recusado
        c.responde(c.retidos.pop(0))            # resposta atrasada
        nv.admin(0xF2, timeout=0.05)            # descarta a atrasada e envia
        self.assertEqual(c.escritas_cc, antes)

    def test_sequencia_normal_atravessa_a_volta_da_fila(self):
        c, nv = self.novo(self.g.NvmeCid, automatico={0xF2: 0, 0x06: 0x5})
        for i in range(7):  # varias voltas na fila de 2 posicoes (troca de fase)
            self.assertEqual(nv.admin(0xF2 if i % 2 else 0x06, timeout=0.05), 0 if i % 2 else 0x5)
        self.assertEqual(len(c.recebidos), 7)
        self.assertEqual(nv.pendentes, set())

    def test_mpinfo_sem_resposta_e_repetido_depois_do_enable(self):
        c, nv = self.novo(self.g.NvmeCid, automatico={0xF2: 0}, reter={0xF2: 1})
        c.write_mem(self.P.BUF_OFF, b"\x9b")  # o "controlador" deixa um byte no buffer do mpinfo
        relogio = iter(range(0, 10 ** 6))
        with mock.patch.object(self.g.time, "time", lambda: next(relogio)), \
             mock.patch.object(self.g.time, "sleep", lambda s: None), \
             mock.patch.object(c, "zero_mem", lambda *a: None):
            d = self.g.le_mpinfo(nv)
        self.assertEqual(c.recebidos, [0xF2, 0xF2])
        self.assertTrue(d and any(d))


if __name__ == "__main__":
    unittest.main()

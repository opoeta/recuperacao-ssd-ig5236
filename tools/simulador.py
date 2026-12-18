#!/usr/bin/env python3
"""Simulador do controlador InnoGrit IG5236 para testar o fluxo de guided_flash.py SEM SSD.

A pilha de verdade (NvmeCid + Nvme do upstream + flash_file do upstream) roda por cima de SimBackend,
que imita o VfioCdev: registradores do BAR0 (CAP, VS, CC, CSTS, AQA, ASQ, ACQ, doorbells) e a
memoria de DMA (atributo 'mem'). Uma thread de trabalho processa os comandos com o atraso de cada um
e escreve as conclusoes na fila de conclusao.

Uso (quem usa TEM que definir NETAC_FW_DIR e NETAC_PACOTE ANTES de importar guided_flash, porque
guided_flash le essas variaveis no import):
    pasta = tempfile.mkdtemp()
    os.environ["NETAC_FW_DIR"] = pasta
    os.environ["NETAC_PACOTE"] = simulador.preparar_firmware(pasta)
    import guided_flash as g
    with simulador.acelerar(0.01):   # opcional: o fluxo tambem dorme no tempo escalado
        g.Fluxo(ui, abrir=lambda: simulador.abrir_simulado("ok", 0.01)).executar("run")
A 'escala' do simulador e o fator de acelerar() tem que ser o MESMO numero: escala so acelera o
controlador; os time.sleep/time.time do fluxo so andam mais rapido dentro de acelerar().

Na linha de comando (sem root, sem hardware): simulador.py [cenario] [escala] [check|run]

Regras do hardware real impostas aqui (e registradas em 'violacoes'):
  - CC.EN=0 com o loader ou o programmer subindo, ou com o loader no ar antes do commit do
    programmer, derruba o controlador de volta ao ROM;
  - mais de TEMPOS["limite_loader"] s sem comando entre o fim do loader e o commit do programmer:
    volta ao ROM;
  - programmer no ar mais de TEMPOS["limite_programmer"] s sem comando: para de responder (travado).
Nada aqui toca em hardware, /dev/vfio ou na pasta firmware/ do repositorio."""
import collections, hashlib, importlib.util, json, os, struct, sys, threading, time, zlib

RAIZ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Tempos em segundos "de verdade" (multiplicados por 'escala'). Aproximados: ajuste aqui.
PISO_OCIOSO_REAL = 0.5  # segundos reais: minimo dos dois limites de ociosidade, em qualquer escala
TEMPOS = {
    "rdy": 0.5,               # CC.EN 0->1 ate CSTS.RDY
    "Identify": 0.01,
    "Download": 0.005,        # por pedaco de 4 KB
    "Commit": 1.0,
    "ToRecovery": 0.2,
    "DDR": 3.0,
    "BrandNew": 5.0,
    "RemoveCheck": 2.0,
    "SmartClean": 5.0,
    "mpinfo": 0.05,
    "SetFWconfig": 0.1,
    "GetFWconfig": 0.05,
    "erro": 0.005,            # comando recusado
    "sobe_loader": 80.0,      # depois do commit do loader, sem responder ao Identify
    "sobe_programmer": 20.0,
    "reinicio_rdisk": 2.0,    # depois do commit do rdisk, o controlador zera CC.EN sozinho
    "limite_loader": 15.0,    # loader no ar sem comando -> volta ao ROM
    "limite_programmer": 15.0,  # programmer no ar sem comando -> trava
}

CENARIOS = {
    "ok": "comeca em ROM mode; tudo funciona ate o disco recuperado",
    "programmer": "comeca no programmer parado (SN ...-V); pula loader e programmer",
    "saudavel": "disco saudavel (SN ...-F, MN INNOGRIT): o fluxo tem que recusar sem gravar",
    "loader_mudo": "depois do commit do loader o controlador nunca mais responde",
    "nand_micron": "mpinfo mostra NAND Micron (0x2C): nao combina com o pacote YMTC",
    "mpinfo_vazio": "mpinfo responde com status 0 mas o buffer vem zerado",
    "falha_removecheck": "RemoveCheck (0xE4 cdw12=5) devolve erro",
    "falha_smartclean": "SmartClean (0xD0) devolve erro depois do rdisk",
    "cid_errado": "depois do loader, as conclusoes vem com CID errado",
}

# (SN, MN, FR) devolvidos pelo Identify em cada personalidade
IDENT = {
    "rom": ("SSD-5236", "MN-5236", "ROM"),
    "loader": ("LDR-5236", "IG5236 LOADER", "LDR"),
    "programmer": ("SSD-DRAM-120216-V", "INNOGRIT", "PROG"),
    "recuperado": ("SSD-DRAM-120216-F", "INNOGRIT", "3SJ11"),
    "saudavel": ("SSD-DRAM-120216-F", "INNOGRIT", "3SJ11"),
}
TODAS = frozenset(IDENT)

# Marcadores dos arquivos falsos de preparar_firmware (o commit decide por eles)
MARCA_LOADER, MARCA_PROG, MARCA_RDISK = b"SIM-LOADER", b"SIM-PROGRAMMER", b"SIM-RDISK"
OFF_MARCA_RDISK = 0x80
# personalidade atual -> (arquivo aceito no commit, para onde vai)
COMMIT_ACEITO = {"rom": "loader", "loader": "programmer", "programmer": "rdisk"}

# (opcode, cdw12 ou None) -> (nome, personalidades que aceitam, exige MAGIC_GRIT/INNO em cdw14/15)
COMANDOS = {
    (0x06, None): ("Identify", TODAS, False),
    (0x11, None): ("Download", frozenset({"rom", "loader", "programmer"}), False),
    (0x10, None): ("Commit", frozenset({"rom", "loader", "programmer"}), False),
    (0xF7, None): ("ToRecovery", frozenset({"rom"}), True),
    (0xE4, 3): ("DDR", frozenset({"programmer"}), True),
    (0xE4, 1): ("BrandNew", frozenset({"programmer", "recuperado"}), True),
    (0xE4, 5): ("RemoveCheck", frozenset({"programmer"}), True),
    (0xD0, None): ("SmartClean", frozenset({"programmer", "recuperado"}), True),
    (0xF2, None): ("mpinfo", frozenset({"programmer"}), True),
    (0xE5, None): ("SetFWconfig", frozenset({"programmer"}), False),
    (0xE6, None): ("GetFWconfig", frozenset({"programmer", "recuperado"}), True),
}

# status NVMe (campo de 15 bits: SC nos bits 0-7, SCT nos bits 8-10)
ST_OPCODE_INVALIDO, ST_CAMPO_INVALIDO, ST_ERRO_INTERNO, ST_FW_INVALIDO = 0x001, 0x002, 0x006, 0x107

CAP = (1 << 37) | (0x0F << 24) | (1 << 16) | 0x3FF  # CSS=NVM, TO=7,5 s, CQR, MQES=1023, DSTRD=0
VS = 0x00010300
REG_AQA, REG_ASQ, REG_ACQ = 0x24, 0x28, 0x30
MAX_FW = 4 << 20


def _pipeline():
    """netac_pipeline do vendor/. Se o modulo carregado nao for o de verdade (um teste pode ter posto
    um falso em sys.modules), carrega outro do arquivo sem registrar."""
    P = sys.modules.get("netac_pipeline")
    if P is not None and all(hasattr(P, n) for n in ("MEM_SIZE", "IOVA_BASE", "SQ0TDBL", "ACQ_OFF")):
        return P
    up = os.environ.get("NETAC_UPSTREAM", os.path.join(RAIZ, "vendor", "netac-nv7000-recovery"))
    arq = os.path.join(up, "tools", "recovery", "netac_pipeline.py")
    spec = importlib.util.spec_from_file_location("netac_pipeline_sim", arq)
    P = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(P)
    return P


class SimBackend:
    """Imita o VfioCdev (rd32, rd64, wr32, wr64, dev_addr, write_mem, read_mem, zero_mem, mem).

    Para inspecao: personalidade (rom, loader, programmer, recuperado, saudavel), subindo (para qual
    personalidade o firmware esta subindo, ou None), travado, violacoes (textos), recebidos (um dict
    por comando: t, personalidade, opcode, nome, cid, cdw10, cdw11, cdw12, status) e eventos.
    O tempo interno e em segundos "de verdade" (relogio real dividido por escala).
    Chame parar() no fim: congela o estado e encerra a thread."""

    def __init__(self, cenario="ok", escala=1.0, P=None, relogio=time.monotonic, log=None):
        if cenario not in CENARIOS:
            raise ValueError(f"cenario desconhecido {cenario!r}; use um de: {', '.join(CENARIOS)}")
        self.P = P or _pipeline()
        self.cenario, self.escala = cenario, float(escala)
        self._relogio, self._log = relogio, log
        self._t0 = relogio()
        self.mem = bytearray(self.P.MEM_SIZE)
        self._cv = threading.Condition(threading.RLock())
        self.violacoes, self.recebidos, self.eventos = [], [], []
        self.personalidade = {"programmer": "programmer", "saudavel": "saudavel"}.get(cenario, "rom")
        self.subindo, self._pronto_em, self._reinicio_em = None, None, None
        self.travado, self._cid_errado, self._recovery = False, False, False
        self._fw, self._conf = bytearray(), None
        self.conf_enviado = None  # ultima pagina CONF aceita (para os testes; nao some no reinicio)
        self._cc, self._aqa, self._asq, self._acq, self._rdy_em = 0, 0, 0, 0, None
        self._geracao, self._fila, self._ocupado = 0, collections.deque(), False
        self._ultima = 0.0
        self._parado = False
        self._reset_filas()
        self._thread = threading.Thread(target=self._trabalha, name="simulador-ig5236", daemon=True)
        self._thread.start()

    # ---- tempo ----
    def agora(self):
        return (self._relogio() - self._t0) / self.escala

    def _dorme(self, segundos):
        self._cv.wait(min(max(segundos, 0.0) * self.escala, 0.02))

    # ---- interface do VfioCdev ----
    def dev_addr(self, off):
        return self.P.IOVA_BASE + off

    def write_mem(self, off, data):
        self.mem[off:off + len(data)] = data

    def read_mem(self, off, n):
        return bytes(self.mem[off:off + n])

    def zero_mem(self, off, n):
        self.mem[off:off + n] = bytes(n)

    def rd32(self, off):
        with self._cv:
            self._avanca()
            if off == 0:
                return CAP & 0xFFFFFFFF
            if off == 4:
                return CAP >> 32
            if off == 8:
                return VS
            if off == self.P.REG_CC:
                return self._cc
            if off == self.P.REG_CSTS:
                return 1 if self._rdy() else 0
            if off == REG_AQA:
                return self._aqa
            return 0

    def rd64(self, off):
        with self._cv:
            self._avanca()
            if off == 0:
                return CAP
            if off == REG_ASQ:
                return self._asq
            if off == REG_ACQ:
                return self._acq
        return self.rd32(off) | (self.rd32(off + 4) << 32)

    def wr32(self, off, v):
        with self._cv:
            self._avanca()
            if off == self.P.REG_CC:
                self._escreve_cc(v)
            elif off == REG_AQA:
                self._aqa = v
            elif off == self.P.SQ0TDBL:
                self._doorbell(v)
            elif off == self.P.SQ0TDBL + 4:
                pass  # doorbell da fila de conclusao: um comando por vez, nunca enche
            self._cv.notify_all()

    def wr64(self, off, v):
        with self._cv:
            if off == REG_ASQ:
                self._asq = v
            elif off == REG_ACQ:
                self._acq = v

    # ---- inspecao ----
    def estado(self):
        """Resumo para uma interface grafica."""
        with self._cv:
            self._avanca()
            falta = None if self.subindo is None else max(0.0, self._pronto_em - self.agora())
            return {"t": self.agora(), "personalidade": self.personalidade, "subindo": self.subindo,
                    "falta_subir": falta, "travado": self.travado, "cc_en": self._cc & 1,
                    "rdy": self._rdy(), "comandos": len(self.recebidos), "violacoes": list(self.violacoes)}

    def parar(self):
        with self._cv:
            self._parado = True
            self._cv.notify_all()
        if threading.current_thread() is not self._thread:
            self._thread.join(2)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.parar()

    # ---- estado interno (sempre com o lock) ----
    def _registra(self, lista, msg):
        lista.append(f"t={self.agora():7.1f}s {msg}")
        if self._log:
            self._log(f"[simulador] {msg}")

    def _viola(self, msg):
        self._registra(self.violacoes, "VIOLACAO: " + msg)
        self._registra(self.eventos, "VIOLACAO: " + msg)

    def _rdy(self):
        return bool(self._cc & 1) and self._rdy_em is not None and self.agora() >= self._rdy_em

    def _reset_filas(self):
        self._sq_head, self._cq_tail, self._fase = 0, 0, 1
        self._geracao += 1  # comandos em andamento sao descartados
        self._fila.clear()

    def _reinicia_controlador(self):
        self._cc, self._rdy_em = 0, None
        self._reset_filas()

    def _vira(self, pers):
        self._registra(self.eventos, f"personalidade: {self.personalidade} -> {pers}")
        self.personalidade, self.subindo, self._pronto_em = pers, None, None
        self._fw, self._conf, self._ultima = bytearray(), None, self.agora()
        if pers == "rom":
            self._cid_errado = self._recovery = False

    def _escreve_cc(self, v):
        antes = self._cc & 1
        self._cc = v
        if antes and not (v & 1):
            if self.subindo in ("loader", "programmer") or self.personalidade == "loader":
                quem = f"{self.subindo} subindo" if self.subindo else "loader no ar"
                self._viola(f"CC.EN=0 com o {quem}: o controlador voltou ao ROM")
                self._vira("rom")
            self._rdy_em = None
            self._reset_filas()
        elif not antes and (v & 1):
            self._rdy_em = self.agora() + TEMPOS["rdy"]

    def _avanca(self):
        """Aplica o que o tempo decide: fim da subida, reinicio pos-rdisk, regras de ociosidade."""
        if self._parado:
            return
        t = self.agora()
        if self.subindo and t >= self._pronto_em:
            destino, pronto = self.subindo, self._pronto_em
            self._vira(destino)
            self._ultima = pronto
            if self.cenario == "cid_errado":
                self._cid_errado = True
        if self._reinicio_em is not None and t >= self._reinicio_em:
            self._reinicio_em = None
            self._vira("recuperado")
            self._reinicia_controlador()
            self._registra(self.eventos, "rdisk: o controlador se reiniciou sozinho (CC.EN=0)")
        if self.subindo or self._ocupado or self._fila:
            return
        ocioso = t - self._ultima
        # Piso em tempo REAL: acelerado (escala 0,01 -> 0,15 s), o limite ficaria menor que o tempo
        # que o Python leva entre dois comandos numa maquina carregada, e o simulador "voltaria ao
        # ROM" por um motivo que nao existe no hardware.
        piso = PISO_OCIOSO_REAL / self.escala
        if self.personalidade == "loader" and ocioso > max(TEMPOS["limite_loader"], piso):
            self._viola(f"loader {ocioso:.1f}s sem comando antes do commit do programmer: voltou ao ROM")
            self._vira("rom")
            self._reinicia_controlador()
        elif self.personalidade == "programmer" and not self.travado and ocioso > max(TEMPOS["limite_programmer"], piso):
            self._viola(f"programmer {ocioso:.1f}s sem comando: o controlador parou de responder")
            self.travado = True

    def _doorbell(self, v):
        qs = (self._aqa & 0xFFF) + 1
        if not self._rdy():
            self._registra(self.eventos, f"doorbell {v} ignorado: controlador nao esta pronto")
            return
        if v >= qs:
            self._registra(self.eventos, f"doorbell {v} fora da fila de {qs} posicoes: ignorado")
            return
        base = self._asq - self.P.IOVA_BASE
        while self._sq_head != v:
            dw = struct.unpack_from("<16I", self.mem, base + self._sq_head * 64)
            self._sq_head = (self._sq_head + 1) % qs
            pers = f"subindo:{self.subindo}" if self.subindo else self.personalidade
            cmd = {"t": self.agora(), "personalidade": pers, "opcode": dw[0] & 0xFF, "nome": None,
                   "cid": dw[0] >> 16, "cdw10": dw[10], "cdw11": dw[11], "cdw12": dw[12], "status": None}
            self.recebidos.append(cmd)
            self._fila.append((self._geracao, cmd, dw))
            self._ultima = self.agora()

    def _conclui(self, cmd, status, dw0):
        """Escreve dw0, dw2 e por ULTIMO dw3 (o leitor nunca ve meia entrada)."""
        qs = ((self._aqa >> 16) & 0xFFF) + 1
        base = self._acq - self.P.IOVA_BASE + self._cq_tail * 16
        cid = (cmd["cid"] + 0x100) & 0xFFFF if self._cid_errado else cmd["cid"]
        struct.pack_into("<III", self.mem, base, dw0, 0, self._sq_head)
        struct.pack_into("<I", self.mem, base + 12, cid | (self._fase << 16) | ((status & 0x7FFF) << 17))
        self._cq_tail = (self._cq_tail + 1) % qs
        if self._cq_tail == 0:
            self._fase ^= 1

    def _trabalha(self):
        with self._cv:
            while not self._parado:
                self._avanca()
                if not self._fila or self.subindo or self.travado or not self._rdy():
                    self._dorme(1.0)
                    continue
                ger, cmd, dw = self._fila[0]
                atraso, executar = self._prepara(cmd, dw)
                self._ocupado = True
                fim = self.agora() + atraso
                while not self._parado and ger == self._geracao and self.agora() < fim:
                    self._dorme(fim - self.agora())
                self._ocupado = False
                if self._parado or ger != self._geracao:
                    continue  # CC.EN=0 no meio: o comando foi descartado
                self._fila.popleft()
                status, dw0 = executar()
                cmd["status"] = status
                self._conclui(cmd, status, dw0)
                self._ultima = self.agora()

    # ---- comandos ----
    def _prepara(self, cmd, dw):
        """Devolve (atraso, funcao que executa o comando e devolve (status, dw0))."""
        op = cmd["opcode"]
        chave = (op, cmd["cdw12"]) if (op, cmd["cdw12"]) in COMANDOS else (op, None)
        if chave not in COMANDOS:
            return TEMPOS["erro"], lambda: (ST_OPCODE_INVALIDO, 0)
        nome, pers, magic = COMANDOS[chave]
        cmd["nome"] = nome
        if self.personalidade not in pers:
            return TEMPOS["erro"], lambda: (ST_OPCODE_INVALIDO, 0)
        if magic and (dw[14], dw[15]) != (self.P.MAGIC_GRIT, self.P.MAGIC_INNO):
            return TEMPOS["erro"], lambda: (ST_CAMPO_INVALIDO, 0)
        return TEMPOS[nome], lambda: (self._executa(nome, cmd, dw), 0)

    def _buffer(self, dw, n=4096):
        off = (dw[6] | (dw[7] << 32)) - self.P.IOVA_BASE
        return off if 0 <= off <= len(self.mem) - n else None

    def _executa(self, nome, cmd, dw):
        if nome == "Identify":
            off = self._buffer(dw)
            if off is None or (dw[10] & 0xFF) != 1:
                return ST_CAMPO_INVALIDO
            sn, mn, fr = IDENT[self.personalidade]
            d = bytearray(4096)
            d[4:24], d[24:64], d[64:72] = sn.encode().ljust(20), mn.encode().ljust(40), fr.encode().ljust(8)
            self.mem[off:off + 4096] = d
            return 0
        if nome == "Download":
            n, pos, off = (dw[10] + 1) * 4, dw[11] * 4, self._buffer(dw)
            if off is None or n > 4096 or pos > len(self._fw) or pos + n > MAX_FW:
                return ST_CAMPO_INVALIDO
            self._fw[pos:pos + n] = self.mem[off:off + n]
            return 0
        if nome == "Commit":
            return self._commit(dw)
        if nome == "ToRecovery":
            self._recovery = True
            return 0
        if nome == "RemoveCheck" and self.cenario == "falha_removecheck":
            return ST_ERRO_INTERNO
        if nome == "SmartClean" and self.cenario == "falha_smartclean":
            return ST_ERRO_INTERNO
        if nome in ("mpinfo", "GetFWconfig"):
            off = self._buffer(dw)
            if off is None:
                return ST_CAMPO_INVALIDO
            d = bytearray(4096)
            fab = {"nand_micron": 0x2C, "mpinfo_vazio": None}.get(self.cenario, 0x9B)
            if nome == "mpinfo" and fab is not None:
                d[0x254:0x25A] = bytes([fab, 0xC5, 0x29, 0x49, 0x20, 0])
                d[:4] = b"INMW"  # cabecalho com o nome de fabrica, como no SSD real
                d[0x1C:0x1C + 16] = b"SIMU0000NOME0001"
                d[0x30:0x30 + 16] = b"SSD Simulado 2TB"
            elif nome == "GetFWconfig" and self._conf:
                d[:] = self._conf
            self.mem[off:off + 4096] = d
            return 0
        if nome == "SetFWconfig":
            off = self._buffer(dw)
            if off is None:
                return ST_CAMPO_INVALIDO
            page = bytes(self.mem[off:off + 4096])
            if page[:4] != b"CONF" or dw[14] != (~zlib.crc32(page)) & 0xFFFFFFFF:
                return ST_CAMPO_INVALIDO
            self._conf = self.conf_enviado = page
            return 0
        return 0  # DDR, BrandNew, RemoveCheck, SmartClean: so o tempo

    def _commit(self, dw):
        fw = bytes(self._fw)
        self._fw = bytearray()
        if fw.startswith(MARCA_LOADER):
            tipo = "loader"
        elif fw.startswith(MARCA_PROG):
            tipo = "programmer"
        elif fw[:4] == b"CMFG" and fw[OFF_MARCA_RDISK:OFF_MARCA_RDISK + len(MARCA_RDISK)] == MARCA_RDISK:
            tipo = "rdisk"
        else:
            tipo = None
        if dw[10] != 0x19 or tipo is None or COMMIT_ACEITO.get(self.personalidade) != tipo:
            self._registra(self.eventos, f"commit recusado em {self.personalidade} (arquivo: {tipo})")
            return ST_FW_INVALIDO
        t = self.agora()
        if tipo == "rdisk":
            self._reinicio_em = t + TEMPOS["reinicio_rdisk"]
        else:
            self.subindo = tipo
            mudo = tipo == "loader" and self.cenario == "loader_mudo"
            self._pronto_em = float("inf") if mudo else t + TEMPOS["sobe_" + tipo]
        self._registra(self.eventos, f"commit do {tipo} aceito em {self.personalidade}")
        return 0


def abrir_simulado(cenario="ok", escala=1.0):
    """Para Fluxo(ui, abrir=lambda: abrir_simulado(...)). O backend fica em nv.b."""
    import guided_flash
    return guided_flash.NvmeCid(SimBackend(cenario, escala, P=guided_flash.P))


ARQUIVOS = {
    "loader": "loader.fw",
    "programmer": "programmer+cust+3SJ11+ymtcx2.fw",
    "rdisk": "rdisk+cust+3SJ11+512b+hcrc+semi+l0ps+iecc+semiswitch+logerr+rel+mstripe+raid+a1perf_raid+ymtcx2-cmfg.fw",
}


def _rdisk_falso():
    """CMFG com 3 paginas: 0 = cabecalho (marcador em 0x80), 1 = CONF, 2 = carga."""
    d = bytearray(3 * 0x1000)
    d[0:4] = b"CMFG"
    struct.pack_into("<I", d, 8, len(d))
    struct.pack_into("<II", d, 0x10, 1, 2)  # segmento CONF: pagina 1
    struct.pack_into("<II", d, 0x18, 2, 3)  # carga: pagina 2
    d[OFF_MARCA_RDISK:OFF_MARCA_RDISK + len(MARCA_RDISK)] = MARCA_RDISK
    d[0x1000:0x1004] = b"CONF"
    d[0x1010:0x1020] = b"conf-simulada".ljust(16, b"\0")
    d[0x2000:0x3000] = bytes((i * 7) & 0xFF for i in range(0x1000))
    return bytes(d)


def preparar_firmware(pasta, nand="YMTC"):
    """Gera em 'pasta' um pacote falso (loader, programmer e rdisk de poucos KB, com os marcadores
    que o simulador reconhece no commit) e o descritor no formato de firmware/pacote-3SJ11.json.
    Devolve o caminho do descritor. Use NETAC_FW_DIR=pasta e NETAC_PACOTE=<retorno> ANTES de
    importar guided_flash. Nunca use a pasta firmware/ do repositorio."""
    pasta = os.path.abspath(pasta)
    if os.path.commonpath([pasta, os.path.join(RAIZ, "firmware")]) == os.path.join(RAIZ, "firmware"):
        raise ValueError("preparar_firmware nao escreve dentro de firmware/ do repositorio")
    m2 = os.path.join(pasta, "m2_0536")
    os.makedirs(m2, exist_ok=True)
    conteudo = {
        "loader": MARCA_LOADER + bytes(range(256)) * 16,       # ~4 KB
        "programmer": MARCA_PROG + bytes(range(256)) * 40,     # ~10 KB
        "rdisk": _rdisk_falso(),                               # 12 KB
    }
    pacote = {"nome": "Pacote FALSO do simulador (nao grave em disco nenhum)", "nand": nand, "pasta": "m2_0536"}
    for chave, dados in conteudo.items():
        with open(os.path.join(m2, ARQUIVOS[chave]), "wb") as f:
            f.write(dados)
        pacote[chave] = {"arquivo": ARQUIVOS[chave], "tamanho_bytes": len(dados),
                         "sha256": hashlib.sha256(dados).hexdigest()}
    caminho = os.path.join(pasta, "pacote-simulado.json")
    with open(caminho, "w") as f:
        json.dump(pacote, f, indent=2)
    return caminho


class acelerar:
    """Faz time.time e time.sleep (do modulo time, usados por guided_flash e netac_pipeline) andarem
    no tempo escalado: sleep(s) dorme s*fator, time() avanca 1/fator mais rapido. Use o MESMO fator
    como 'escala' do simulador. Vale para todas as threads enquanto durar (o simulador usa
    time.monotonic e nao e afetado)."""

    def __init__(self, fator):
        self.fator = float(fator)

    def __enter__(self):
        self._time, self._sleep = time.time, time.sleep
        r0, base, mono, dorme, f = time.monotonic(), time.time(), time.monotonic, time.sleep, self.fator
        time.time = lambda: base + (mono() - r0) / f
        time.sleep = lambda s: dorme(max(0.0, s) * f)
        return self

    def __exit__(self, *a):
        time.time, time.sleep = self._time, self._sleep


def main():
    import tempfile
    cenario = sys.argv[1] if len(sys.argv) > 1 else "ok"
    escala = float(sys.argv[2]) if len(sys.argv) > 2 else 1.0
    modo = sys.argv[3] if len(sys.argv) > 3 else "run"
    if cenario not in CENARIOS or modo not in ("check", "run"):
        print("uso: simulador.py [cenario] [escala] [check|run]\ncenarios:")
        for k, v in CENARIOS.items():
            print(f"  {k:18s} {v}")
        sys.exit(1)
    with tempfile.TemporaryDirectory() as pasta:
        os.environ["NETAC_FW_DIR"] = pasta
        os.environ["NETAC_PACOTE"] = preparar_firmware(pasta)
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        import guided_flash as g

        class TerminalEscalado(g.Terminal):
            def ler(self, timeout):  # select nao e afetado por acelerar()
                return super().ler(timeout * escala)

        abertos = []

        def abrir():
            abertos.append(abrir_simulado(cenario, escala))
            abertos[-1].b._log = print
            return abertos[-1]
        print(f"SIMULACAO: cenario {cenario!r} ({CENARIOS[cenario]}), escala {escala}")
        with acelerar(escala):
            codigo = g.Fluxo(TerminalEscalado(), abrir=abrir).executar(modo)
        if abertos:
            sim = abertos[-1].b
            sim.parar()
            print(f"\n[simulador] personalidade final: {sim.personalidade} | comandos: {len(sim.recebidos)}")
            print("[simulador] violacoes:", sim.violacoes or "nenhuma")
        print("codigo de saida:", codigo)
        sys.exit(codigo)


if __name__ == "__main__":
    main()

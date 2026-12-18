#!/usr/bin/env python3
"""Fluxo guiado de recuperacao de SSD InnoGrit IG5236 (ROM mode "MN-5236", ~2 GB) em UM UNICO PROCESSO.

Uso (como root, normalmente via scripts/linux/05-check.sh e 06-run.sh):
  guided_flash.py check   -> so leitura
  guided_flash.py run     -> loader -> programmer -> DDR/mpinfo -> etapa destrutiva, com confirmacoes

Pontos importantes aprendidos na pratica (veja docs/09-como-funciona.md):
  - Loader e programmer sao confirmados JUNTOS no inicio: o controlador volta ao ROM se ficar parado.
  - Depois de um commit o script NAO toca no CC (limpar CC.EN reinicia o controlador e derruba o loader):
    manda UM Identify e espera a resposta (o loader pode levar ~80 s).
  - Em qualquer falha o script NAO sai: mantem o dispositivo aberto (hold), porque o dispositivo morre
    quando o processo que o segura termina.
Este arquivo depende do netac_pipeline.py do projeto upstream (MIT), baixado em vendor/."""
import hashlib, json, os, select, signal, struct, sys, time, traceback

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FW_DIR = os.environ.get("NETAC_FW_DIR", os.path.join(ROOT, "firmware"))
UPSTREAM = os.environ.get("NETAC_UPSTREAM", os.path.join(ROOT, "vendor", "netac-nv7000-recovery"))
PACOTE = os.environ.get("NETAC_PACOTE", os.path.join(FW_DIR, "pacote-3SJ11.json"))
os.environ["NETAC_FW_DIR"] = FW_DIR
os.environ.setdefault("NETAC_QSIZE", "2")
sys.path.insert(0, os.path.join(UPSTREAM, "tools", "recovery"))
try:
    import netac_pipeline as P
except ImportError as e:
    print(f"Nao consegui importar netac_pipeline de {UPSTREAM}/tools/recovery ({e}).")
    print("Rode scripts/linux/01-baixar-upstream.sh ou defina NETAC_UPSTREAM.")
    sys.exit(2)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # oem.py (tambem sob python -I)
import oem

for _nome in ("VfioCdev", "Nvme", "flash_file", "cmfg_conf_page", "MAGIC_GRIT",
              "MAGIC_INNO", "BUF_OFF", "REG_CC", "REG_CSTS", "CDEV", "ASQ_OFF", "ACQ_OFF", "SQ0TDBL"):
    if not hasattr(P, _nome):
        print(f"O netac_pipeline.py do upstream nao tem '{_nome}'. O projeto upstream mudou.")
        print("Use o commit registrado em logs/upstream-commit.txt (git checkout <commit>).")
        sys.exit(2)


class NvmeCid(P.Nvme):
    """Nvme do upstream com a fila administrativa conferida pelo CID.

    O submit() do upstream devolve a primeira resposta que aparece na fila de conclusao, sem olhar
    o CID. Se um comando estoura o tempo e a resposta dele chega depois, ela seria lida como a
    resposta do comando seguinte (com o status e o buffer do comando errado). Aqui:
      - enquanto um comando estiver sem resposta, nenhum comando novo e enviado. A fila so e liberada
        quando a resposta atrasada chega (e e descartada) ou por um enable() (que reinicia o
        controlador e as filas);
      - uma resposta com CID que nao foi enviado, ou que chega durante a espera de outro comando,
        e tratada como FALHA do comando (o firmware nao devolve o CID certo ou reprocessou um
        comando antigo). O upstream aceitaria essa resposta como se fosse a certa.
    Limite: os chamadores escrevem no buffer (BUF_OFF) ANTES de chamar admin(). A protecao do buffer
    depende de o fluxo nunca escrever nele com um comando pendente: em guided_flash.py todo comando
    sem resposta leva a hold ou a enable antes da proxima escrita. Nada aqui escreve no CC.
    O vendor/ nao e alterado: o commit fixado e conferido pelos scripts."""

    def __init__(self, backend):
        super().__init__(backend)
        self.pendentes = set()

    def enable(self, timeout=30.0):
        r = super().enable(timeout=timeout)
        self.pendentes = set()  # o reset do controlador descarta os comandos em andamento
        return r

    def _coleta(self):
        """Consome UMA entrada da fila de conclusao, se houver. Devolve (cid, dw0, status, era_pendente)
        ou None."""
        base = P.ACQ_OFF + self.cq_head * 16
        dw3 = struct.unpack_from("<I", self.b.mem, base + 12)[0]
        if ((dw3 >> 16) & 1) != self.phase:
            return None
        dw0 = struct.unpack_from("<I", self.b.mem, base)[0]
        cid, status = dw3 & 0xFFFF, (dw3 >> 17) & 0x7FFF
        self.cq_head = (self.cq_head + 1) % self.qsize
        self.b.wr32(self.cq_db_off, self.cq_head)
        if self.cq_head == 0:
            self.phase ^= 1
        era = cid in self.pendentes
        self.pendentes.discard(cid)
        return cid, dw0, status, era

    @staticmethod
    def _inesperado(r, esperado):
        print(f"  CID INESPERADO: chegou cid {r[0]} (status 0x{r[2]:04x} dw0=0x{r[1]:08x}), "
              f"{'esperava ' + str(esperado) if esperado else 'nenhum comando pendente'}. "
              "O firmware nao devolveu o CID certo: o comando e tratado como falha.")

    def submit(self, dwords, timeout=10.0):
        while (r := self._coleta()) is not None:
            if not r[3]:
                self._inesperado(r, None)
                return None, None, None
            print(f"  resposta atrasada descartada: cid {r[0]} status 0x{r[2]:04x} dw0=0x{r[1]:08x}")
        if self.pendentes:
            print(f"  cid {', '.join(map(str, sorted(self.pendentes)))} ainda sem resposta: "
                  "comando NAO enviado (so a resposta atrasada ou um enable liberam a fila)")
            return None, None, None
        cid = self.cid
        self.cid = (self.cid % 0xFFFE) + 1
        dwords[0] = (dwords[0] & 0xFFFF) | (cid << 16)
        self.b.write_mem(P.ASQ_OFF + self.sq_tail * 64, struct.pack("<16I", *dwords))
        self.sq_tail = (self.sq_tail + 1) % self.qsize
        self.pendentes.add(cid)
        self.b.wr32(P.SQ0TDBL, self.sq_tail)
        t0 = time.time()
        while time.time() - t0 < timeout:
            r = self._coleta()
            if r is None:
                time.sleep(0.002)
            elif r[0] == cid:
                return r[:3]
            else:
                self._inesperado(r, cid)  # cid continua pendente: so um enable libera a fila
                return None, None, None
        return None, None, None


def le_mpinfo(nv, tentativas=12):
    """Le o mpinfo com retentativas. Se uma tentativa estourou o tempo, a fila fica presa no comando
    sem resposta; aqui (depois do programmer, antes da etapa destrutiva) o enable e permitido e a libera."""
    d = None
    for _ in range(tentativas):
        if nv.pendentes:
            nv.enable(timeout=20)
        d = nv.get_mpinfo(0, verbose=False)
        if d and any(d):
            break
        time.sleep(5)
    return d

try:
    with open(PACOTE) as _f:
        PK = json.load(_f)
except (OSError, ValueError) as e:
    print(f"Nao consegui ler o descritor do pacote de firmware ({PACOTE}): {e}")
    sys.exit(2)

M2 = os.path.join(FW_DIR, PK["pasta"])
LOADER = PK["loader"]["arquivo"]
PROG = PK["programmer"]["arquivo"]
RDISK = PK["rdisk"]["arquivo"]
SHA = {
    LOADER: PK["loader"]["sha256"],
    PROG: PK["programmer"]["sha256"],
    RDISK: PK["rdisk"]["sha256"],
}
MFR = {0x9B: "YMTC", 0x2C: "Micron", 0xAD: "SK hynix", 0xEC: "Samsung",
       0x98: "Kioxia/Toshiba", 0x45: "SanDisk"}
if PK["nand"] not in MFR.values():
    print(f"Pacote com 'nand' desconhecida: {PK['nand']!r}. Use um de: {', '.join(MFR.values())}.")
    sys.exit(2)
GRIT, INNO = P.MAGIC_GRIT, P.MAGIC_INNO
ALL1 = 0xFFFFFFFFFFFFFFFF


def path(n):
    return os.path.join(M2, n)


def verify():
    ok = True
    for n, want in SHA.items():
        if not os.path.isfile(path(n)):
            print("FALTANDO:", path(n)); ok = False; continue
        got = hashlib.sha256(open(path(n), "rb").read()).hexdigest()
        print(("OK            " if got == want else "HASH DIFERENTE ") + n)
        ok = ok and got == want
    return ok


def snap(nv):
    b = nv.b
    return (b.rd64(0), b.rd32(8), b.rd32(P.REG_CC), b.rd32(P.REG_CSTS))


def fmt(s):
    return f"CAP=0x{s[0]:016x} VS=0x{s[1]:08x} CC=0x{s[2]:08x} CSTS=0x{s[3]:08x}"


def wait_reset(nv, label, maxs=45):
    """Espera PASSIVA (sem escrever) o controlador se reiniciar sozinho."""
    t0 = time.time()
    last = None
    while time.time() - t0 < maxs:
        s = snap(nv)
        if s != last:
            print(f"[{label}] t={time.time() - t0:5.1f}s {fmt(s)}")
            last = s
        if s[0] == ALL1:
            print(f"[{label}] BAR0 passou a ler 0xFFFF... (dispositivo nao responde)")
            return "dead"
        if (s[2] & 1) == 0:
            time.sleep(2)
            return "reset"
        time.sleep(0.25)
    print(f"[{label}] o controlador nao se reiniciou em {maxs}s; seguindo mesmo assim")
    return "no-reset"


def identify_once(nv, label):
    """UM enable e UM Identify, com paciencia longa."""
    status, csts, dt = nv.enable(timeout=30)
    print(f"[{label}] enable -> {status} CSTS=0x{csts:08x} em {dt:.1f}s")
    if status != "ready":
        return None
    st = nv.admin(0x06, cdw10=1, nsid=0, prp1=nv.b.dev_addr(P.BUF_OFF), timeout=30)
    if st != 0:
        return None
    d = nv.b.read_mem(P.BUF_OFF, 4096)
    f = lambda a, b: d[a:b].decode("latin1").strip("\x00 ")
    ident = (f(4, 24), f(24, 64), f(64, 72))
    print(f"[{label}] SN={ident[0]!r} MN={ident[1]!r} FR={ident[2]!r}")
    return ident


def settle(nv, label, maxs=150):
    """Depois de um commit: NAO mexe no CC. Se o controlador se reiniciou sozinho (CC.EN=0),
    faz o enable completo; senao manda UM Identify e espera ate maxs segundos pela resposta."""
    time.sleep(3)
    s = snap(nv)
    print(f"[{label}] {fmt(s)}")
    if s[0] == ALL1:
        print(f"[{label}] BAR0 le 0xFFFF... (dispositivo nao responde)")
        return None
    if (s[2] & 1) == 0:
        print(f"[{label}] o controlador se reiniciou sozinho (CC.EN=0); enable completo")
        time.sleep(2)
        return identify_once(nv, label)
    t0 = time.time()
    st = nv.admin(0x06, cdw10=1, nsid=0, prp1=nv.b.dev_addr(P.BUF_OFF), timeout=maxs, verbose=False)
    dt = time.time() - t0
    s = snap(nv)
    print(f"[{label}] Identify sem tocar no CC -> status={st} apos {dt:.1f}s | {fmt(s)}")
    if st is None:
        if s[0] != ALL1 and (s[2] & 1) == 0:
            print(f"[{label}] o controlador se reiniciou durante a espera; enable completo")
            return identify_once(nv, label)
        return None
    if st != 0:
        return None
    d = nv.b.read_mem(P.BUF_OFF, 4096)
    f = lambda a, b: d[a:b].decode("latin1").strip("\x00 ")
    ident = (f(4, 24), f(24, 64), f(64, 72))
    print(f"[{label}] SN={ident[0]!r} MN={ident[1]!r} FR={ident[2]!r}")
    return ident


def conf_com_nome(conf, nome):
    """A pagina CONF do rdisk com o nome de fabrica nos campos de modelo e serie, ou None (fica a
    original). So quando os dois campos vem vazios (como no rdisk 3.S.J.11): nada mais muda."""
    if not nome:
        print("  CONF: sem nome escolhido; vai o CONF original (nome generico)")
        return None
    if len(conf) != oem.TAM or not oem.vazios(conf):
        print("  CONF: os campos do nome nao estao vazios neste rdisk; vai o CONF original")
        return None
    try:
        novo = bytes(oem.aplica(conf, *nome))
    except ValueError as e:
        print(f"  CONF: nome invalido ({e}); vai o CONF original")
        return None
    print(f"  CONF: com o nome: modelo {nome[0]!r}, serie {nome[1]!r}")
    return novo


def show_mpinfo(d, label):
    if d is None:
        print(f"[{label}] mpinfo: sem resposta"); return None
    out = os.path.join(FW_DIR, f"mpinfo_{label}.bin")
    try:
        with open(out, "wb") as f:
            f.write(d)
    except OSError as e:
        out = f"(nao salvo: {e})"
    print(f"[{label}] mpinfo salvo em {out} | bytes nao-zero: {sum(1 for b in d if b)}/4096")
    print("  primeiros 64 bytes:", d[:64].hex())
    achou = set()
    for i in range(64):
        e = d[0x24E + 6 * i: 0x24E + 6 * i + 6]
        if len(e) < 6 or e in (b"\x00" * 6, b"\xff" * 6):
            continue
        achou.add(e[0])
        print(f"  entrada {i:02d}: {e.hex()}  fabricante: {MFR.get(e[0], 'desconhecido')}")
    if not achou:
        print("  nenhuma entrada de NAND em 0x24E (offset vem do projeto ssd-flash-id; nao verificado neste disco)")
    return achou


class Terminal:
    """Interface do fluxo com quem opera. O fluxo so conversa por estes 5 metodos; o registro
    (log) continua saindo por print(), inclusive o do netac_pipeline, e quem roda o fluxo decide
    para onde vai o stdout. Uma interface grafica implementa os mesmos metodos.

      etapa(nome)               avisa em que etapa o fluxo entrou (ETAPAS); aqui nao mostra nada
      confirmar(texto, frase)   pergunta BLOQUEANTE (sem keepalive); True so se digitou a frase
      pedir_frase(texto, frase) mostra um pedido de frase e volta na hora (o fluxo faz o keepalive)
      segurando(msg, codigo)    o fluxo entrou em hold: mostrar a mensagem e como encerrar
      ler(timeout)              resposta digitada (sem espacos nas pontas), "" se so Enter, ou
                                None se nada chegou em timeout segundos. Sem resposta possivel
                                (terminal caiu), espera o timeout e devolve None: nunca aborta.

    Regras para qualquer implementacao (a grafica, por socket, inclusive):
      - etapa, pedir_frase e segurando voltam NA HORA: etapa("programmer") roda entre o loader e o
        programmer, onde nao pode haver pausa, e outras rodam sem keepalive. Envio para uma janela
        lenta vai por fila. O mesmo vale para o stdout do log: nunca um pipe que possa encher.
      - ler respeita o timeout: dele dependem o keepalive (3 s) e o registro do hold.
      - pedir_frase e segurando descartam respostas pendentes: um clique ou Enter antigo nao pode
        responder a pergunta nova.
      - confirmar devolve False se nao houver quem responda.
      - Se um metodo levantar excecao, o Fluxo registra e segue como se nao houvesse resposta
        (ver Fluxo._ui): uma interface que cai nunca derruba o processo que segura o disco."""

    def etapa(self, nome):
        pass

    def confirmar(self, texto, frase):
        print("\n" + "=" * 64 + "\n" + texto)
        try:
            r = input(f"Para continuar, digite exatamente {frase} (Enter aborta): ")
        except EOFError:
            return False
        return r.strip() == frase

    def pedir_frase(self, texto, frase):
        print("\n" + "=" * 64 + "\n" + texto)
        print(f"Digite exatamente {frase} e Enter (ABORTAR para desistir). Keepalive ativo.")
        self._descarta_teclas()

    def segurando(self, msg, codigo):
        print("\n" + msg)
        print("Processo mantido ABERTO. Em outro terminal: lspci -nn -d 1dbe: ; sudo dmesg | tail")
        print("Aperte Enter aqui para encerrar (isso fecha o dispositivo VFIO).")
        self._descarta_teclas()

    def ler(self, timeout):
        try:
            r, _, _ = select.select([sys.stdin], [], [], timeout)
            linha = sys.stdin.readline() if r else None
        except (OSError, ValueError):  # EIO de um terminal que sumiu: igual a EOF
            linha = ""
        if linha is None:
            return None
        if not linha:  # EOF (terminal caiu): ninguem mais responde, mas o processo segue
            time.sleep(timeout)
            return None
        return linha.strip()

    @staticmethod
    def _descarta_teclas():
        """Enters digitados durante as esperas longas nao podem responder a proxima pergunta."""
        try:
            import termios
            termios.tcflush(sys.stdin, termios.TCIFLUSH)
        except Exception:
            pass


# Etapas anunciadas por Fluxo, na ordem em que podem ocorrer.
ETAPAS = ("verificacao", "identificacao", "loader", "programmer", "ddr_mpinfo",
          "confirmacao_destrutiva", "destrutiva", "finalizacao")


class Encerra(BaseException):
    """Fim do fluxo com um codigo de saida. BaseException: nao pode ser pego por 'except Exception'."""

    def __init__(self, codigo):
        super().__init__(codigo)
        self.codigo = codigo


def is_prog(ident):
    return "INNOGRIT" in ident[1] or "SSD-DRAM" in ident[0]


def prog_parado(ident):
    """Programmer ja rodando no INICIO. Um SSD saudavel tambem se chama INNOGRIT, mas o serial
    visto termina em -F; o do programmer termina em -V (observado em um unico disco)."""
    return ident[0].startswith("SSD-DRAM") and ident[0].endswith("-V")


def download_nsid0(nv, data, label):
    off = 0
    while off < len(data):
        part = data[off:off + 4096]
        nv.b.zero_mem(P.BUF_OFF, 4096)
        nv.b.write_mem(P.BUF_OFF, part)
        st = nv.admin(0x11, cdw10=(len(part) - 1) >> 2, cdw11=off >> 2, nsid=0,
                      prp1=nv.b.dev_addr(P.BUF_OFF), timeout=15, verbose=False)
        if st != 0:
            print(f"  [{label}] chunk #{off // 4096} status={st}")
            return False
        if off % (4096 * 64) == 0:
            print(f"  [{label}] chunk #{off // 4096} ok")
        off += len(part)
    print(f"  [{label}] download ok ({len(data)} bytes)")
    return True


def abrir_dispositivo():
    if "NETAC_CDEV" not in os.environ:
        print("Defina NETAC_CDEV (use scripts/linux/05-check.sh ou 06-run.sh).")
        raise Encerra(2)
    return NvmeCid(P.VfioCdev(P.CDEV))


class Fluxo:
    """O fluxo de recuperacao, sem saber quem opera. 'ui' segue a interface descrita em Terminal;
    'abrir' devolve o objeto Nvme (o dispositivo real, ou um controlador simulado).
    O keepalive e o tempo entre loader e programmer ficam aqui, nunca na interface."""

    def __init__(self, ui, abrir=abrir_dispositivo, nome=None):
        """'nome': (modelo, serie) escolhido pela pessoa para gravar no CONF. None: fica o CONF do
        rdisk como veio (nome generico INNOGRIT)."""
        if nome is not None and not oem.nome_valido(*nome):
            raise ValueError("nome escolhido inválido")
        self.ui, self.abrir, self.nome_escolhido = ui, abrir, nome
        self.nv = None
        self.armado = False  # depois da checagem de identidade, qualquer erro inesperado vira hold
        self.etapa_atual = None
        self._falhas_ui = set()

    def _ui(self, metodo, *args, padrao=None):
        """Chama a interface. Se ela levantar excecao, registra (uma vez por metodo) e devolve
        'padrao': a interface caindo nao pode derrubar o processo que segura o dispositivo.
        Para 'ler', espera o timeout antes de devolver None, para o laco nao girar sem pausa."""
        try:
            return getattr(self.ui, metodo)(*args)
        except Exception as e:
            if metodo not in self._falhas_ui:
                self._falhas_ui.add(metodo)
                print(f"[interface] {metodo} falhou ({type(e).__name__}: {e}); o fluxo segue sem resposta dela")
            if metodo == "ler":
                time.sleep(args[0])
            return padrao

    def executar(self, modo):
        """Roda 'check' ou 'run' e devolve o codigo de saida (0 = ok ou abortado antes de gravar)."""
        try:
            self._executar(modo)
            return 0
        except Encerra as e:
            return e.codigo
        except Exception:
            if not self.armado:
                raise
            traceback.print_exc()
            try:
                self.hold("ERRO inesperado (veja acima).")
            except Encerra as e:
                return e.codigo

    def _etapa(self, nome):
        self.etapa_atual = nome
        self._ui("etapa", nome)

    def hold(self, msg, codigo=3):
        """Mantem o dispositivo aberto (ele morre quando o processo que o segura termina) ate
        quem opera responder; enquanto isso, registra mudancas nos registradores. Sem interface
        que responda, segura para sempre (so o corte de energia resolve, como antes)."""
        if self._ui("segurando", msg, codigo, padrao=False) is False:
            print("\n" + msg)  # a interface nao mostrou a mensagem: ao menos o log a registra
        last = None
        while self._ui("ler", 5) is None:
            s = snap(self.nv)
            if s != last:
                print(f"  [hold] {fmt(s)}")
                last = s
        raise Encerra(codigo)

    def gate(self, texto, frase):
        if self._ui("confirmar", texto, frase, padrao=False) is not True:
            print("Abortado.")
            raise Encerra(0)

    def gate_alive(self, texto, frase):
        """Como gate(), mas manda um mpinfo (so leitura) a cada 3 s para manter o controlador ativo.
        So Enter, ou terminal caido, nao abortam; qualquer outro texto aborta em hold.
        Sem a frase exata, a etapa destrutiva nunca comeca, nem com a interface fora do ar."""
        self._ui("pedir_frase", texto, frase)
        while True:
            resp = self._ui("ler", 3)
            if resp == frase:
                return
            if resp:
                self.hold("Abortado pelo usuario; o rdisk NAO foi gravado (loader/programmer ja foram).")
            if self.nv.get_mpinfo(0, verbose=False) is None:
                self.hold("O controlador parou de responder enquanto esperava a confirmacao.")

    def _executar(self, modo):
        hold = self.hold
        self._etapa("verificacao")
        if not verify():
            print("Arquivos ausentes ou com hash diferente. Nada foi enviado ao SSD.")
            raise Encerra(2)

        self._etapa("identificacao")
        nv = self.nv = self.abrir()
        print(f"estado inicial: {fmt(snap(nv))}")
        if snap(nv)[0] == ALL1:
            print("BAR0 ja le 0xFFFF...: faca um desligamento completo da energia antes de tentar.")
            raise Encerra(2)
        ident = identify_once(nv, "inicio")
        if not ident:
            print("sem identidade no inicio. Nada foi gravado.")
            raise Encerra(3)
        rom = "MN-5236" in ident[1] or "SSD-5236" in ident[0]
        if modo == "check":
            print(f"\nModo check: nada foi gravado. ROM mode: {rom}")
            return
        if not rom and not prog_parado(ident):
            print(f"\nEste disco NAO esta em ROM mode nem parado no programmer (SN={ident[0]!r} MN={ident[1]!r}).\n"
                  "Pode ser um SSD saudavel. Nada foi gravado.")
            raise Encerra(4)

        self.armado = True
        nand = next((k for k, v in MFR.items() if v == PK["nand"]), None)

        # ---- etapa 1: ToRecovery + loader ----
        if rom:
            self._etapa("loader")
            self.gate("ETAPAS 1 e 2 (SEM PAUSA ENTRE ELAS): ToRecovery (0xF7), GRAVAR loader.fw e depois\n"
                      f"GRAVAR {PROG} (pacote para NAND {PK['nand']}).\n"
                      "O controlador volta ao ROM se ficar parado entre as duas etapas, entao nao ha como pausar.\n"
                      f"Se a NAND nao for {PK['nand']}, o disco pode sumir do barramento.\n"
                      "Evidencia: marcacao NTEF na NAND, PN e data do QC (nao e prova).\n"
                      "A etapa destrutiva (BrandNew/rdisk) so ocorre depois, com outra confirmacao.",
                      "GRAVAR LOADER E PROGRAMMER")
            nv.enable(timeout=20)
            st = nv.to_recovery()
            print("ToRecovery:", st)
            if st is None:
                # a fila fica presa nesse comando: o download do loader nem seria enviado
                hold("ToRecovery sem resposta. Nada foi gravado.")
            time.sleep(2)
            if not P.flash_file(nv, path(LOADER)):
                hold("FALHOU a gravacao do loader.")
            print("\n[pos-loader] SEM mexer no CC: um unico Identify, esperando ate 150 s pela resposta...")
            ident = settle(nv, "pos-loader", maxs=150)
            if ident is None:
                hold("Sem resposta depois do loader.")

        # ---- etapa 2: programmer ----
        if not is_prog(ident):
            self._etapa("programmer")
            print(f"\nETAPA 2 (sem pausa; ja confirmada no inicio): gravando {PROG}")
            if not P.flash_file(nv, path(PROG)):
                hold("FALHOU a gravacao do programmer.")
            ident = settle(nv, "pos-programmer", maxs=150)
            if not ident or not is_prog(ident):
                hold("Sem identidade de programmer depois do commit (veja o log).")

        # ---- DDR + mpinfo ----
        self._etapa("ddr_mpinfo")
        nv.enable(timeout=20)
        ddr = nv.admin(0xE4, cdw12=3, cdw14=GRIT, cdw15=INNO, timeout=30)
        print("DDR eye:", ddr)
        if ddr != 0:
            hold("FALHOU o treino de DDR. A etapa destrutiva NAO foi feita.")
        time.sleep(5)
        d = le_mpinfo(nv)
        vistos = show_mpinfo(d, "pos_programmer")
        if vistos is None:
            hold("Sem mpinfo: nao da para conferir a NAND. A etapa destrutiva NAO foi feita.")
        outros = (vistos & set(MFR)) - {nand}
        if outros and nand not in vistos:
            hold(f"NAND {', '.join(MFR[c] for c in outros)} nao combina com o pacote {PK['nand']}. "
                 "A etapa destrutiva NAO foi feita.")
        textos = oem.textos_mpinfo(bytes(d)) if d else None
        if textos:
            print(f"textos no mpinfo: produto {textos[0]!r}, codigo {textos[1]!r}")
        nome_fab = tuple(self.nome_escolhido) if self.nome_escolhido else None
        print("nome a gravar:", f"modelo {nome_fab[0]!r}, serie {nome_fab[1]!r}" if nome_fab
              else "nenhum escolhido (fica o nome generico)")
        frase, alerta = "APAGAR E GRAVAR RDISK", f"NAND conferida pelo mpinfo: {PK['nand']}."
        if vistos & set(MFR) != {nand}:
            frase = "APAGAR SEM CONFIRMAR A NAND"
            alerta = f"ATENCAO: o mpinfo NAO confirmou NAND {PK['nand']}. So continue com prova fisica do chip."

        # ---- etapa 3: destrutiva ----
        self._etapa("confirmacao_destrutiva")
        self.gate_alive("ETAPA 3 (SEM VOLTA): BrandNew + RemoveCheck, gravar rdisk, CONF, commit 0x19,\n"
                        "SmartClean e BrandNew final. Todos os dados antigos serao perdidos.\n" + alerta + "\n" +
                        (f"Nome escolhido: {nome_fab[0]}, serie {nome_fab[1]} (vai junto no CONF)." if nome_fab else
                         "Sem nome escolhido: o SSD fica com o nome generico (da para gravar depois)."), frase)
        self._etapa("destrutiva")

        def vendor(nome, opcode, cdw12=0):
            st = nv.admin(opcode, cdw12=cdw12, cdw14=GRIT, cdw15=INNO, timeout=60)
            print(f"{nome}: {st}")
            return st == 0

        nv.enable(timeout=20)
        for nome, cdw12 in (("BrandNew", 1), ("RemoveCheck", 5)):
            if not vendor(nome, 0xE4, cdw12):
                hold(f"FALHOU {nome}. O rdisk NAO foi gravado.")
        time.sleep(2)
        with open(path(RDISK), "rb") as f:
            data = f.read()
        nv.enable(timeout=20)
        if not download_nsid0(nv, data, "rdisk"):
            hold("FALHOU o download do rdisk.")
        if data[:4] == b"CMFG":
            conf, _ = P.cmfg_conf_page(data)
            if not conf:
                hold("rdisk CMFG sem pagina CONF. Commit NAO enviado.")
            conf_nome = conf_com_nome(conf, nome_fab)
            st = nv.set_fwconfig(conf_nome if conf_nome is not None else conf)
            print("CONF 0xE5:", st)
            if conf_nome is not None and st is not None and st != 0:
                # o controlador respondeu com erro (nao ficou comando pendente): tenta o CONF original
                print("  o CONF com o nome foi recusado; mandando o CONF original (o nome pode ser gravado "
                      "depois, na Pos-recuperacao)")
                st = nv.set_fwconfig(conf)
                print("CONF 0xE5 (original):", st)
            if st != 0:
                hold("FALHOU a gravacao da pagina CONF. Commit NAO enviado.")
        time.sleep(3)
        st = nv.admin(0x10, cdw10=0x19, nsid=0, timeout=180)
        print("commit 0x19 ->", st)
        if st != 0:
            hold("FALHOU o commit do rdisk.")

        self._etapa("finalizacao")
        wait_reset(nv, "pos-rdisk", maxs=60)
        print("pos-rdisk:", identify_once(nv, "pos-rdisk"))
        nv.enable(timeout=20)
        falhou = [n for n, op, c in (("SmartClean", 0xD0, 0), ("BrandNew", 0xE4, 1)) if not vendor(n, op, c)]
        final = identify_once(nv, "final")
        print("IDENT FINAL:", final)
        if nome_fab and final and final[1] != nome_fab[0]:
            print(f"(o nome {nome_fab[0]!r} deve aparecer depois do corte de energia; se nao aparecer, "
                  "grave-o pela Pos-recuperacao)")
        if not final:
            falhou.append("Identify final")
        energia = "desligue o PC e corte a energia (chave da fonte) por ~30 s. Reiniciar NAO basta."
        if falhou:
            hold(f"rdisk gravado, mas FALHOU: {', '.join(falhou)}. Guarde o log. Depois " + energia, 5)
        hold("FIM. AGORA: " + energia, 0)


class SemQuebra:
    """Saida que ignora erro de escrita: terminal ou pipe caido nao pode matar o processo."""
    def __init__(self, f):
        self.f = f

    def write(self, s):
        try:
            return self.f.write(s)
        except OSError:
            return len(s)

    def flush(self):
        try:
            self.f.flush()
        except OSError:
            pass


def main():
    sys.stdout, sys.stderr = SemQuebra(sys.stdout), SemQuebra(sys.stderr)
    # Ctrl+C ou queda do terminal no meio da gravacao deixariam o disco pela metade
    for nome in ("SIGINT", "SIGHUP", "SIGQUIT", "SIGTERM", "SIGTSTP"):
        if hasattr(signal, nome):
            signal.signal(getattr(signal, nome), signal.SIG_IGN)
    modo = sys.argv[1] if len(sys.argv) > 1 else "check"
    if modo not in ("check", "run"):
        print("uso: guided_flash.py [check|run]"); sys.exit(1)
    if os.geteuid() != 0:
        print("rode com sudo"); sys.exit(1)
    sys.exit(Fluxo(Terminal()).executar(modo))


if __name__ == "__main__":
    main()

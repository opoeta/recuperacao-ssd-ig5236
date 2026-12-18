#!/usr/bin/env python3
"""Executor: o UNICO processo que segura o SSD. Roda o Fluxo de guided_flash.py e conversa com
interfaces (a janela grafica, ou tools/cliente.py no terminal) por um socket Unix.

Uso (como root; normalmente lancado com systemd-run, para sobreviver se a janela fechar):
  executor.py --modo check|run
  executor.py --modo run --simular ok --escala 0.05     (sem SSD e sem root; ver tools/simulador.py)

A janela pode fechar, cair ou reconectar a qualquer momento: o fluxo, o keepalive e o hold seguem
aqui. Nada que uma interface faca (ou deixe de fazer) bloqueia o fluxo.

PROTOCOLO (versao 1): JSON, uma mensagem por linha, UTF-8.
  cliente -> executor
    {"tipo": "ola", "versao": 1, "desde": N}   pede os eventos com seq > N (0 = todos)
    {"tipo": "resposta", "id": K, "texto": "..."}  responde ao pedido K (ignorado se K nao esta aberto)
    {"tipo": "tchau"}                          depois do evento "fim": o executor pode sair
  executor -> cliente
    {"tipo": "ola", "versao", "pid", "modo", "simulacao", "escala", "dev", "log", "seq"}   primeira mensagem,
        fora da numeracao; "simulacao" e o cenario ou null (a janela mostra a faixa SIMULACAO)
    eventos numerados, todos com "seq" e "t" (hora unix):
    {"tipo": "log", "texto"}                      uma linha do registro
    {"tipo": "etapa", "nome"}                     ver guided_flash.ETAPAS
    {"tipo": "pedido", "id", "modo", "texto", "frase", "codigo"}
        modo "confirmar": a resposta e conferida aqui contra "frase" (so a frase exata segue)
        modo "frase": etapa destrutiva; "" (so Enter) e ignorado; a frase exata segue; qualquer
                      outro texto (ex.: ABORTAR) aborta em hold
        modo "hold": qualquer resposta encerra o processo e fecha o dispositivo
    {"tipo": "resposta", "id", "texto"}           o que foi recebido para o pedido aberto
    {"tipo": "pedido_fechado", "id"}              o pedido nao aceita mais respostas
    {"tipo": "fim", "codigo"}                     o fluxo terminou com esse codigo de saida
"""
import argparse, collections, contextlib, fcntl, json, os, queue, signal, socket, stat, struct, sys, tempfile, threading, time, traceback

VERSAO = 1
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if os.path.join(ROOT, "tools") not in sys.path:  # rodando com python3 -I, a pasta do script nao entra
    sys.path.insert(0, os.path.join(ROOT, "tools"))
MAX_LINHA = 64 * 1024        # mensagem maior que isso derruba o cliente
MAX_RESPOSTA = 200           # caracteres aproveitados de uma resposta
FILA_CLIENTE = 20000         # eventos NOVOS pendentes por cliente antes de desconecta-lo
MAX_CLIENTES = 8             # conexoes simultaneas
_ACORDA = object()           # so acorda o escritor
ESPERA_OLA = 10              # segundos para um cliente novo mandar o "ola"
# Relogio e sono REAIS, guardados no import: na simulacao, simulador.acelerar() troca time.time e
# time.sleep do processo inteiro, e a hora do registro tem que continuar sendo a de verdade.
_agora, _dormir = time.time, time.sleep


class Registro:
    """Eventos numerados: guarda todos (para a reconexao), grava o log em texto e repassa aos
    clientes. publicar() nunca bloqueia por causa de um cliente."""

    def __init__(self, log=None):
        # RLock: publicar() -> Cliente.enviar() -> fila cheia -> fechar() -> sair() pega a trava de novo
        self.lock = threading.RLock()
        self.eventos = []
        self.clientes = set()
        self.log = log

    def publicar(self, evento):
        with self.lock:
            evento = dict(evento, seq=len(self.eventos) + 1, t=round(_agora(), 3))
            self.eventos.append(evento)
            self._grava(evento)
            for c in list(self.clientes):
                c.enviar(evento)
        return evento["seq"]

    def _grava(self, e):
        if not self.log:
            return
        tipo = e["tipo"]
        if tipo == "log":
            linha = e["texto"]
        elif tipo == "pedido":
            linha = f"[pedido {e['id']} {e['modo']}] {e['texto']}" + (f" | frase: {e['frase']}" if e.get("frase") else "")
        elif tipo == "resposta":
            linha = f"[resposta {e['id']}] {e['texto']!r}"
        else:
            linha = f"[{tipo}] " + " ".join(f"{k}={v}" for k, v in e.items() if k not in ("tipo", "seq", "t"))
        try:
            self.log.write(time.strftime("%H:%M:%S ", time.localtime(e["t"])) + linha + "\n")
            self.log.flush()
        except (OSError, ValueError):
            pass

    def assinar(self, cliente, desde):
        """Manda os eventos com seq > desde e passa a mandar os novos, sem buraco nem repeticao."""
        with self.lock:
            cliente.replay(self.eventos[max(0, desde):])
            self.clientes.add(cliente)

    def sair(self, cliente):
        with self.lock:
            self.clientes.discard(cliente)


class SaidaRegistro:
    """Substitui stdout/stderr: cada linha impressa (inclusive pelo netac_pipeline) vira evento."""

    def __init__(self, registro):
        self.r, self.buf, self.lock = registro, "", threading.Lock()

    def write(self, s):
        with self.lock:
            self.buf += s
            *linhas, self.buf = self.buf.split("\n")
        for linha in linhas:
            self.r.publicar({"tipo": "log", "texto": linha})
        return len(s)

    def flush(self):
        pass

    def isatty(self):
        return False


class UiSocket:
    """A interface do Fluxo (ver guided_flash.Terminal) por eventos. Cada pergunta e um pedido com
    id; so respostas ao pedido aberto contam, entao um clique antigo nunca responde a pergunta nova."""

    def __init__(self, registro, escala=1.0):
        self.r = registro
        self.escala = escala  # na simulacao: os tempos do Fluxo (keepalive de 3 s etc.) encolhem junto
        self.respostas = queue.Queue()
        self.lock = threading.Lock()
        self.aberto = None   # (id, modo) do pedido que aceita respostas
        self.n = 0

    # chamado pelas threads dos clientes
    def receber(self, pid, texto):
        """So guarda resposta ao pedido aberto (o resto e descartado aqui, sem crescer fila)."""
        if isinstance(pid, bool) or not isinstance(pid, int) or not isinstance(texto, str):
            return
        texto = texto[:MAX_RESPOSTA].encode("utf-8", "replace").decode("utf-8")
        with self.lock:
            if not self.aberto or pid != self.aberto[0]:
                return
        if self.respostas.qsize() < 16:
            self.respostas.put((pid, texto))

    def _abre(self, modo, texto, frase=None, codigo=None):
        with self.lock:
            self.n += 1
            self.aberto = (self.n, modo)
        while True:  # respostas que chegaram antes desta pergunta nao valem para ela
            try:
                self.respostas.get_nowait()
            except queue.Empty:
                break
        self.r.publicar({"tipo": "pedido", "id": self.n, "modo": modo, "texto": texto,
                         "frase": frase, "codigo": codigo})

    def _fecha(self):
        with self.lock:
            pid, self.aberto = self.aberto[0], None
        self.r.publicar({"tipo": "pedido_fechado", "id": pid})

    def _espera(self, timeout):
        """Primeira resposta ao pedido aberto em ate timeout segundos (None = sem limite)."""
        fim = None if timeout is None else time.monotonic() + timeout
        while True:
            resta = None if fim is None else fim - time.monotonic()
            if resta is not None and resta <= 0:
                return None
            try:
                pid, texto = self.respostas.get(timeout=resta)
            except queue.Empty:
                return None
            with self.lock:
                aberto = self.aberto
            if aberto and pid == aberto[0]:
                texto = texto.strip()
                if texto or aberto[1] != "frase":  # Enter vazio na frase nao vira evento (nem log)
                    self.r.publicar({"tipo": "resposta", "id": pid, "texto": texto})
                return texto

    # os 5 metodos do Fluxo
    def etapa(self, nome):
        self.r.publicar({"tipo": "etapa", "nome": nome})

    def confirmar(self, texto, frase):
        self._abre("confirmar", texto, frase)
        resp = self._espera(None)
        self._fecha()
        return resp == frase

    def pedir_frase(self, texto, frase):
        self._abre("frase", texto, frase)

    def segurando(self, msg, codigo):
        self._abre("hold", msg, codigo=codigo)

    def ler(self, timeout):
        timeout *= self.escala
        with self.lock:
            aberto = self.aberto
        if not aberto:
            _dormir(timeout)
            return None
        resp = self._espera(timeout)
        if resp is not None and (aberto[1] == "hold" or resp):
            self._fecha()  # em "frase", so Enter mantem o pedido aberto
        return resp


class Cliente:
    def __init__(self, conn, servidor):
        self.conn, self.s = conn, servidor
        self.fila = queue.Queue(FILA_CLIENTE)
        self.anteriores = collections.deque()  # replay da reconexao: fora do limite da fila
        self.fechado = threading.Event()
        self.saudou = threading.Event()

    def replay(self, eventos):
        self.anteriores.extend(eventos)
        try:
            self.fila.put_nowait(_ACORDA)  # o escritor pode estar parado no fila.get()
        except queue.Full:
            pass

    def enviar(self, msg):
        if self.fechado.is_set():
            return
        try:
            self.fila.put_nowait(msg)
        except queue.Full:  # cliente lento: desconecta; ele reconecta e pede o que perdeu
            self.fechar()

    def fechar(self):
        if self.fechado.is_set():
            return
        self.fechado.set()
        self.s.registro.sair(self)
        try:
            self.conn.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self.fila.put_nowait(None)
        except queue.Full:
            pass

    def escritor(self):
        try:
            while not self.fechado.is_set():
                if self.anteriores:
                    msg = self.anteriores.popleft()
                else:
                    msg = self.fila.get()
                    if msg is None:
                        break
                    if msg is _ACORDA:
                        continue
                    if self.anteriores:  # chegou replay depois do evento novo: manda o replay antes
                        self.anteriores.append(msg)
                        continue
                self.conn.sendall((json.dumps(msg, ensure_ascii=False) + "\n").encode("utf-8", "replace"))
        except Exception:  # qualquer falha so derruba ESTE cliente; ele reconecta
            pass
        finally:
            self.fechar()
            self.conn.close()

    def leitor(self):
        try:
            f = self.conn.makefile("rb")
            self.conn.settimeout(ESPERA_OLA)
            while not self.fechado.is_set():
                linha = f.readline(MAX_LINHA + 1)
                if not linha or len(linha) > MAX_LINHA:
                    break
                try:
                    msg = json.loads(linha)
                except ValueError:
                    continue
                if isinstance(msg, dict):
                    if msg.get("tipo") == "ola" and not self.saudou.is_set():
                        self.saudou.set()
                        self.conn.settimeout(None)
                    self.s.mensagem(self, msg)
        except Exception:
            pass
        finally:
            self.fechar()


class Servidor:
    """Socket Unix em 'pasta'. Como root, a pasta e do root (0755) e so o socket e entregue ao uid:
    nada do que o usuario controla e seguido como symlink. So aceita o uid permitido e o root
    (conferido por SO_PEERCRED). O flock em pasta/executor.lock impede um segundo executor."""

    def __init__(self, pasta, uid, registro, ui, info):
        self.pasta, self.uid, self.registro, self.ui, self.info = pasta, uid, registro, ui, info
        self.tchau = threading.Event()
        self.terminou = threading.Event()
        self.caminho = os.path.join(pasta, "executor.sock")

    def iniciar(self):
        root = os.geteuid() == 0
        os.makedirs(self.pasta, mode=0o755 if root else 0o700, exist_ok=True)
        st = os.lstat(self.pasta)
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.geteuid():
            raise RuntimeError(f"{self.pasta} nao e um diretorio nosso; recusando")
        os.chmod(self.pasta, 0o755 if root else 0o700)
        self.trava = os.open(os.path.join(self.pasta, "executor.lock"), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(self.trava, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(self.trava)
            raise RuntimeError("ja existe um executor rodando (so um processo pode segurar o SSD)")
        if os.path.lexists(self.caminho):
            os.unlink(self.caminho)  # sobra de um executor que morreu: a trava e nossa
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        antes = os.umask(0o177)  # o socket ja nasce 0600
        try:
            self.sock.bind(self.caminho)
        finally:
            os.umask(antes)
        if root:
            os.chown(self.caminho, self.uid, -1, follow_symlinks=False)
        self.sock.listen(8)
        threading.Thread(target=self._aceita, name="aceita", daemon=True).start()

    def _aceita(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                if self.sock.fileno() < 0:
                    return  # socket fechado no fim
                _dormir(0.2)  # EMFILE e afins: espera e continua aceitando
                continue
            try:
                self._atende(conn)
            except Exception:
                conn.close()

    def _atende(self, conn):
        try:
            _, uid, _ = struct.unpack("3i", conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED,
                                                            struct.calcsize("3i")))
        except OSError:
            uid = -1
        if uid not in (0, self.uid):
            self.registro.publicar({"tipo": "log", "texto": f"[executor] conexao recusada do uid {uid}"})
            conn.close()
            return
        vivos = sum(1 for t in threading.enumerate() if t.name == "leitor")
        if vivos >= MAX_CLIENTES:
            conn.close()  # conexoes demais: o fluxo vale mais que um cliente
            return
        c = Cliente(conn, self)
        threading.Thread(target=c.escritor, name="escritor", daemon=True).start()
        threading.Thread(target=c.leitor, name="leitor", daemon=True).start()

    def mensagem(self, cliente, msg):
        tipo = msg.get("tipo")
        if tipo == "ola":
            desde = msg.get("desde", 0)
            if not isinstance(desde, int) or isinstance(desde, bool):
                desde = 0
            with self.registro.lock:  # o "ola" sai antes do replay e de qualquer evento novo
                cliente.replay([dict(self.info, tipo="ola", versao=VERSAO, seq=len(self.registro.eventos))])
                self.registro.assinar(cliente, desde)
        elif tipo == "resposta":
            pid, texto = msg.get("id"), msg.get("texto")
            if isinstance(pid, int) and not isinstance(pid, bool) and isinstance(texto, str):
                self.ui.receber(pid, texto)
        elif tipo == "tchau" and self.terminou.is_set():  # tchau antes do fim nao vale
            self.tchau.set()

    def fechar(self):
        try:
            self.sock.close()
            os.unlink(self.caminho)
        except OSError:
            pass


def abre_log(pasta, prefixo, uid):
    """Cria o log sem seguir symlink e sem reaproveitar arquivo. Como root, a pasta tem que ser do
    root (/var/log/ig5236): numa pasta do usuario, ele poderia apontar o caminho para outro lugar."""
    os.makedirs(pasta, mode=0o755, exist_ok=True)
    st = os.lstat(pasta)
    if os.geteuid() == 0 and (not stat.S_ISDIR(st.st_mode) or st.st_uid != 0 or st.st_mode & 0o022):
        raise RuntimeError(f"a pasta de registros {pasta} nao e segura")
    base = os.path.join(pasta, time.strftime(f"{prefixo}-%Y%m%d-%H%M%S"))
    for n in range(100):
        nome = base + (f"-{n}" if n else "") + ".log"
        try:
            fd = os.open(nome, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o644)
        except FileExistsError:
            continue
        return nome, os.fdopen(fd, "w", encoding="utf-8", errors="replace")
    raise RuntimeError(f"nao consegui criar um log novo em {pasta}")


def uid_padrao():
    for var in ("PKEXEC_UID", "SUDO_UID"):
        if os.environ.get(var, "").isdigit():
            return int(os.environ[var])
    return os.getuid()


def main(argv=None):
    a = argparse.ArgumentParser(description="Executor da recuperacao IG5236 (segura o SSD).")
    a.add_argument("--modo", choices=("check", "run"), required=True)
    a.add_argument("--simular", metavar="CENARIO", help="sem SSD: usa tools/simulador.py")
    a.add_argument("--escala", type=float, default=1.0, help="multiplica os tempos da simulacao (0 < escala <= 1)")
    a.add_argument("--dev", help="endereco PCI do SSD (so informativo: vai no 'ola' para a janela conferir)")
    a.add_argument("--uid", type=int, default=uid_padrao(), help="usuario que pode conectar")
    a.add_argument("--pasta", help="pasta do socket (padrao: /run/ig5236, ou /run/user/UID/ig5236 na simulacao)")
    a.add_argument("--logs", help="pasta dos registros (padrao: /var/log/ig5236 como root; a da pessoa na simulacao)")
    a.add_argument("--modelo", help="(run) modelo a gravar no CONF, no lugar do nome de fabrica")
    a.add_argument("--serie", help="(run) numero de serie a gravar no CONF (junto com --modelo)")
    a.add_argument("--espera-fim", type=float, default=600, help="segundos esperando 'tchau' depois do fim")
    a = a.parse_args(argv)

    # Ctrl+C, queda da sessao ou 'kill' comum no meio da gravacao deixariam o disco pela metade
    for nome in ("SIGINT", "SIGHUP", "SIGQUIT", "SIGTERM", "SIGTSTP", "SIGPIPE"):
        if hasattr(signal, nome):
            signal.signal(getattr(signal, nome), signal.SIG_IGN)
    simular = a.simular is not None
    if not 0 < a.escala <= 1 or (a.escala != 1.0 and not simular):
        print("--escala vai de 0 a 1 e so vale com --simular", file=sys.stderr)
        return 1
    if not simular and os.geteuid() != 0:
        print("rode como root (ou use --simular)", file=sys.stderr)
        return 1
    nome = None
    if a.modelo is not None or a.serie is not None:
        import oem
        if a.modo != "run" or not oem.nome_valido(a.modelo, a.serie):
            print("--modelo e --serie vao juntos, so no modo run, com texto ASCII visivel "
                  "(modelo ate 40 caracteres, serie ate 20)", file=sys.stderr)
            return 1
        nome = (a.modelo, a.serie)
    pasta = a.pasta or (f"/run/user/{os.getuid()}/ig5236" if simular else "/run/ig5236")

    if simular:
        import simulador
        tmp = tempfile.mkdtemp(prefix="ig5236-sim-")
        os.environ["NETAC_FW_DIR"] = tmp
        os.environ["NETAC_PACOTE"] = simulador.preparar_firmware(tmp)

    import caminhos
    logs = a.logs or (caminhos.LOGS_ROOT if os.geteuid() == 0 else caminhos.logs_usuario())
    nome_log, log = abre_log(logs, f"executor-{a.modo}{'-sim' if simular else ''}", a.uid)
    registro = Registro(log)
    ui = UiSocket(registro, a.escala if a.simular else 1.0)
    info = {"pid": os.getpid(), "modo": a.modo, "simulacao": a.simular, "escala": a.escala, "log": nome_log,
            "dev": a.dev, "nome": [a.modelo, a.serie] if nome else None}
    servidor = Servidor(pasta, a.uid, registro, ui, info)
    try:
        servidor.iniciar()
    except (OSError, RuntimeError) as e:
        print(f"executor nao iniciou: {e}", file=sys.stderr)
        return 2
    print(f"executor {os.getpid()}: socket {servidor.caminho}, log {nome_log}", file=sys.stderr)

    sys.stdout = sys.stderr = SaidaRegistro(registro)
    registro.publicar({"tipo": "log", "texto": f"[executor] modo={a.modo} simulacao={a.simular} escala={a.escala}"})
    codigo = 1
    try:
        import guided_flash as g
        if simular:
            import simulador
            if a.simular not in simulador.CENARIOS:
                print(f"cenario desconhecido: {a.simular}. Use um de: {', '.join(simulador.CENARIOS)}")
                raise SystemExit(1)
            abrir = lambda: simulador.abrir_simulado(a.simular, a.escala)
            relogio = simulador.acelerar(a.escala)  # os sleeps do Fluxo andam na mesma escala
        else:
            abrir, relogio = g.abrir_dispositivo, contextlib.nullcontext()
        with relogio:
            codigo = g.Fluxo(ui, abrir, nome=nome).executar(a.modo)
    except SystemExit as e:  # guided_flash recusa o pacote no import
        codigo = e.code if isinstance(e.code, int) else 2
    except Exception:  # so chega aqui antes do ponto sem volta (depois dele, o Fluxo segura)
        traceback.print_exc()
    servidor.terminou.set()
    registro.publicar({"tipo": "fim", "codigo": codigo})
    servidor.tchau.wait(a.espera_fim)
    servidor.fechar()
    if simular:
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)
    return codigo


if __name__ == "__main__":
    sys.exit(main())

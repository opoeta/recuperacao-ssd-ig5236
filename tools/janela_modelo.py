#!/usr/bin/env python3
"""Logica da janela grafica (tools/janela.py), SEM GTK: protocolo do executor, estado do fluxo,
pedidos, validacao da frase, reconexao e os textos das paginas. Tudo aqui e testado em
tests/test_janela_modelo.py; a janela so desenha o que este modulo decide.

  Modelo     aplica as mensagens do executor (ver o docstring de tools/executor.py) e diz o que
             mostrar e o que pode ser enviado. Nao e seguro entre threads: a janela so o usa na
             thread da interface.
  Conexao    thread que fala com o socket do executor, reconecta sozinha a cada 2 s pedindo
             "desde" o ultimo seq e entrega o que chega por uma fila.
  lancar_simulacao   lanca o executor em modo simulacao (sem root e sem SSD), solto da janela.

Regras que valem para qualquer interface (as mesmas do cliente de terminal):
  - no pedido "frase" (etapa destrutiva) so sai daqui a frase exata ou ABORTAR; um erro de
    digitacao nunca vira aborto por acidente;
  - a resposta leva o id do pedido que estava na tela: um clique antigo nunca responde a pergunta nova;
  - nada aqui mata o executor: fechar a janela, cair ou reconectar nao muda o fluxo."""
import ast, json, os, queue, re, select, socket, subprocess, sys, tempfile, threading, time

VERSAO = 1
ABORTAR = "ABORTAR"
ROOT = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
TOOLS = os.path.join(ROOT, "tools")
sys.path.insert(0, TOOLS) if TOOLS not in sys.path else None
import oem
try:  # onde fica cada coisa, do repositorio ou instalado pelo pacote (tools/caminhos.py)
    import caminhos
    INSTALADO = bool(caminhos.INSTALADO)
    ROOT_HELPER = caminhos.ROOT_HELPER
    LOGS = caminhos.logs_usuario()          # registros da pessoa (simulacoes)
    _pastas_de_logs = caminhos.pastas_de_logs
except Exception:  # sem o caminhos.py a janela ainda abre, como se rodasse do repositorio
    INSTALADO, ROOT_HELPER = False, os.path.join(ROOT, "ig5236-root")
    LOGS = os.path.join(ROOT, "logs")
    _pastas_de_logs = lambda: [LOGS]
APP_INSTALADO = "/usr/bin/ig5236-recuperacao"   # o que o pacote poe no sistema
APT = "/usr/bin/apt-get"


def pastas_de_logs():
    """Pastas onde ha registros: a do root (executor real, teste do disco) e a da pessoa."""
    try:
        return [p for p in _pastas_de_logs() if isinstance(p, str) and p]
    except Exception:
        return [LOGS]


def log_permitido(caminho):
    """Caminho real do registro se ele esta direto numa das pastas de registros; senao None."""
    if not isinstance(caminho, str) or not caminho:
        return None
    real = os.path.realpath(caminho)
    return real if os.path.dirname(real) in [os.path.realpath(p) for p in pastas_de_logs()] else None
RECONEXAO = 2.0              # segundos entre tentativas de conexao
MAX_LINHA = 1 << 20          # linha maior que isso derruba a conexao (o executor nao manda)
MAX_LOG = 4 << 20            # bytes lidos do fim de um arquivo de log
ESCALA_MIN, ESCALA_MAX, ESCALA_PADRAO = 0.01, 1.0, 0.05

# Copia de guided_flash.ETAPAS com o texto mostrado (importar guided_flash exige o vendor/ e o
# firmware; o teste confere que as duas listas continuam iguais).
ETAPAS = (
    ("verificacao", "Verificação dos arquivos"),
    ("identificacao", "Identificação do SSD"),
    ("loader", "Loader"),
    ("programmer", "Programmer"),
    ("ddr_mpinfo", "DDR e mpinfo (conferência da NAND)"),
    ("confirmacao_destrutiva", "Confirmação da etapa destrutiva"),
    ("destrutiva", "Etapa destrutiva (rdisk)"),
    ("finalizacao", "Finalização"),
)
NOMES_ETAPAS = tuple(n for n, _ in ETAPAS)

CENARIOS_PADRAO = (
    ("ok", "recuperação completa, sem falhas"),
    ("programmer", "disco já parado no programmer"),
    ("saudavel", "SSD saudável (o fluxo recusa)"),
    ("loader_mudo", "sem resposta depois do loader"),
    ("nand_micron", "NAND diferente da do pacote"),
    ("mpinfo_vazio", "mpinfo sem entradas de NAND"),
    ("falha_removecheck", "falha no RemoveCheck"),
    ("falha_smartclean", "falha no SmartClean"),
    ("cid_errado", "resposta com CID errado"),
)

CODIGOS = {
    0: "terminou sem erro (ou foi abortado antes de gravar)",
    1: "erro antes de começar",
    2: "arquivos ou ambiente com problema; nada foi enviado ao SSD",
    3: "falha no fluxo (veja o registro)",
    4: "o disco não está em ROM mode; nada foi gravado",
    5: "rdisk gravado, mas a finalização falhou (guarde o registro)",
}


def significado_codigo(codigo):
    return CODIGOS.get(codigo, "código desconhecido (veja o registro)")


# ---------------------------------------------------------------- cenarios e diagnostico
def cenarios(caminho=None):
    """Lista [(nome, descricao)] dos cenarios de tools/simulador.py. Tolerante: le a constante
    CENARIOS sem executar o modulo; se nao der, tenta importar; se nao der, usa a lista fixa."""
    caminho = caminho or os.path.join(TOOLS, "simulador.py")
    bruto = None
    try:
        with open(caminho, encoding="utf-8") as f:
            arvore = ast.parse(f.read())
        for no in arvore.body:
            alvos = no.targets if isinstance(no, ast.Assign) else [no.target] if isinstance(no, ast.AnnAssign) else []
            if any(isinstance(a, ast.Name) and a.id == "CENARIOS" for a in alvos) and no.value is not None:
                bruto = ast.literal_eval(no.value)
    except (OSError, SyntaxError, ValueError, TypeError, MemoryError, RecursionError):
        bruto = None
    if bruto is None and os.path.isfile(caminho) and os.path.dirname(os.path.abspath(caminho)) == TOOLS:
        try:
            if TOOLS not in sys.path:
                sys.path.insert(0, TOOLS)
            import simulador
            bruto = simulador.CENARIOS
        except (Exception, SystemExit):
            bruto = None
    saida = _normaliza_cenarios(bruto)
    return saida or list(CENARIOS_PADRAO)


def _normaliza_cenarios(bruto):
    saida = []
    try:
        pares = bruto.items() if isinstance(bruto, dict) else bruto
        for par in pares or ():
            if isinstance(par, str):
                nome, desc = par, ""
            else:
                nome, desc = par[0], par[1]
                if isinstance(desc, dict):
                    desc = desc.get("descricao", "")
            if isinstance(nome, str) and nome:
                saida.append((nome, desc if isinstance(desc, str) else ""))
    except (TypeError, IndexError, KeyError, AttributeError):
        return []
    return saida


ESTADOS_ITEM = ("ok", "aviso", "erro", "info")


def normaliza_itens(itens):
    """Itens do diagnostico com todas as chaves como texto e o estado em ESTADOS_ITEM."""
    saida = []
    for i in itens if isinstance(itens, (list, tuple)) else ():
        if not isinstance(i, dict):
            continue
        estado = i.get("estado")
        saida.append({
            "id": str(i.get("id", "")),
            "titulo": str(i.get("titulo") or i.get("id") or "?"),
            "estado": estado if estado in ESTADOS_ITEM else "info",
            "detalhe": str(i.get("detalhe") or ""),
            "correcao": str(i.get("correcao") or ""),
        })
    return saida


def descreve_dispositivo(d):
    """(titulo, subtitulo) de um dict de diagnostico.dispositivos()."""
    if not isinstance(d, dict):
        return str(d), ""
    titulo = " ".join(str(x) for x in (d.get("endereco"), d.get("id")) if x) or "dispositivo"
    if d.get("rom_mode"):
        titulo += " (ROM mode)"
    partes = []
    for chave, rotulo in (("modelo", "modelo"), ("serial", "serial"), ("firmware_rev", "firmware"),
                          ("driver", "driver"), ("nvme", "nvme"), ("cdev", "cdev"),
                          ("power_state", "energia")):
        if d.get(chave):
            partes.append(f"{rotulo}: {d[chave]}")
    if d.get("montado"):
        partes.append("TEM PARTIÇÃO MONTADA")
    return titulo, " · ".join(partes)


def diagnosticar():
    """Roda tools/diagnostico.py (chame numa thread, nunca na da interface). Devolve
    (itens, dispositivos, resumo). Nunca levanta: sem o modulo, devolve um item explicando."""
    try:
        if TOOLS not in sys.path:
            sys.path.insert(0, TOOLS)
        import diagnostico
    except (Exception, SystemExit) as e:
        item = {"id": "diagnostico", "titulo": "Diagnóstico indisponível", "estado": "info",
                "detalhe": f"Uma parte do aplicativo não pôde ser carregada ({type(e).__name__}: {e}). "
                           "Baixe o aplicativo de novo.",
                "correcao": ""}
        return [item], [], "O diagnóstico não está disponível nesta cópia do aplicativo."
    try:
        itens = normaliza_itens(diagnostico.rodar())
    except (Exception, SystemExit) as e:
        itens = [{"id": "diagnostico", "titulo": "O diagnóstico falhou", "estado": "erro",
                  "detalhe": f"{type(e).__name__}: {e}", "correcao": ""}]
    try:
        devs = [d for d in diagnostico.dispositivos() if isinstance(d, dict)]
    except (Exception, SystemExit):
        devs = []
    try:
        texto = str(diagnostico.resumo(itens))
    except (Exception, SystemExit):
        texto = ""
    return itens, devs, texto


# ---------------------------------------------------------------- registro (linhas mostradas)
def classifica(texto):
    """Marca de destaque de uma linha do registro: "erro", "atencao", "hold" ou ""."""
    if any(p in texto for p in ("FALHOU", "ERRO", "Traceback", "HASH DIFERENTE", "FALTANDO", "CID INESPERADO")):
        return "erro"
    if "ATENCAO" in texto or "ATENÇÃO" in texto:
        return "atencao"
    if "hold" in texto.lower():
        return "hold"
    return ""


def filtra(linhas, termo):
    """Linhas (texto, marca) que contem o termo, sem diferenciar maiusculas."""
    termo = (termo or "").strip().casefold()
    if not termo:
        return list(linhas)
    return [l for l in linhas if termo in l[0].casefold()]


def listar_logs(pasta=None):
    """Arquivos de registro, do mais novo para o mais antigo:
    [{"nome", "caminho", "tamanho", "mtime", "executor"}]. Sem 'pasta', junta todas as pastas de
    registros (pastas_de_logs). Uma pasta ausente ou sem permissao de leitura so nao entra."""
    saida = []
    for onde in ([pasta] if pasta else pastas_de_logs()):
        try:
            nomes = os.listdir(onde)
        except OSError:
            continue
        for nome in nomes:
            caminho = os.path.join(onde, nome)
            try:
                st = os.lstat(caminho)
            except OSError:
                continue
            if nome.startswith(".") or not os.path.isfile(caminho) or os.path.islink(caminho):
                continue
            saida.append({"nome": nome, "caminho": caminho, "tamanho": st.st_size, "mtime": st.st_mtime,
                          "executor": nome.startswith("executor-")})
    saida.sort(key=lambda a: (-a["mtime"], a["nome"]))
    return saida


def ler_log(caminho, limite=MAX_LOG):
    """Linhas (texto, marca) de um arquivo de registro; so o fim, se for maior que 'limite'."""
    with open(caminho, "rb") as f:
        f.seek(0, os.SEEK_END)
        tamanho = f.tell()
        f.seek(max(0, tamanho - limite))
        dados = f.read(limite)
    linhas = dados.decode("utf-8", "replace").splitlines()
    saida = []
    if tamanho > limite:
        linhas = linhas[1:]
        saida.append((f"(arquivo grande: mostrando só os últimos {limite // 1024} KiB)", "atencao"))
    saida.extend((l, classifica(l)) for l in linhas)
    return saida


def tamanho_legivel(n):
    for unidade in ("B", "KiB", "MiB"):
        if n < 1024 or unidade == "MiB":
            return f"{n:.0f} {unidade}" if unidade == "B" else f"{n:.1f} {unidade}"
        n /= 1024


# ---------------------------------------------------------------- modelo
class Modelo:
    """Estado do fluxo visto pela janela. aplicar(msg) recebe cada mensagem do executor e devolve
    uma lista de efeitos para a interface desenhar:
      ("ola", info)            conectou (info = a mensagem "ola")
      ("reiniciar", motivo)    outro executor respondeu: o estado foi zerado; refaca a conexao
      ("linhas", [(texto, marca), ...])   linhas novas do registro
      ("etapa", nome)
      ("pedido", pedido)       abriu um pedido (dict do protocolo)
      ("resposta", id, texto)  o executor recebeu uma resposta
      ("pedido_fechado", id)
      ("fim", codigo)"""

    def __init__(self):
        self.zerar()

    def zerar(self):
        self.ultimo = 0            # maior seq aplicado: a reconexao pede so o que vem depois
        self.ola = None            # ultima mensagem "ola"
        self.pid = None
        self.incompativel = False  # versao de protocolo diferente: so mostra, nao responde
        self.etapa = None
        self.etapas_vistas = []
        self.pedido = None         # pedido aberto (dict) ou None
        self.respondido = None     # id do pedido que ja recebeu resposta que o fecha
        self.abortado = False      # uma confirmacao foi recusada
        self.codigo = None         # codigo do "fim"
        self.fim_gravacao = False  # o hold final ("FIM. AGORA: ...", codigo 0) de um run apareceu
        self.linhas = []           # tudo que foi para o registro: (texto, marca)
        self._esperando_ola = False

    # ---- o que a interface consulta
    @property
    def modo(self):
        return (self.ola or {}).get("modo")

    @property
    def simulacao(self):
        """Nome do cenario se o executor esta simulando; None no executor real."""
        return (self.ola or {}).get("simulacao") or None

    @property
    def terminou(self):
        return self.codigo is not None

    def em_andamento(self):
        """Ha um executor conhecido que ainda nao terminou (fechar a janela nao o encerra)."""
        return self.ola is not None and self.codigo is None

    def desfecho(self):
        """Como o fluxo terminou (None se ainda nao terminou):
          "concluida"        run que chegou ao hold final ("FIM. AGORA")
          "desistiu"         run com codigo 0 sem chegar ao fim: a pessoa desistiu, nada foi gravado
          "parcial"          rdisk gravado, mas a finalizacao falhou (codigo 5)
          "falhou"           qualquer outro codigo diferente de 0
          "check_rom"        check ok, SSD em ROM mode (pode recuperar)
          "check_programmer" check ok, SSD parado no programmer (tambem pode recuperar)
          "check_saudavel"   check ok, mas o SSD nao esta em ROM mode: nada a recuperar
          "check_travado"    o SSD nao ficou pronto (firmware travado): este metodo nao o alcanca"""
        if self.codigo is None:
            return None
        if self.codigo == 5:
            return "parcial"
        if self.codigo != 0:
            return "check_travado" if self.modo == "check" and check_travado(self.linhas) else "falhou"
        if self.modo == "check":
            return {"rom": "check_rom", "programmer": "check_programmer"}.get(estado_do_check(self.linhas),
                                                                              "check_saudavel")
        return "concluida" if self.fim_gravacao else "desistiu"

    def texto_simulacao(self):
        if not self.simulacao:
            return ""
        return (f"SIMULAÇÃO — cenário “{self.simulacao}”, escala {(self.ola or {}).get('escala')}. "
                "Nenhum SSD está sendo usado.")

    def estado_etapas(self):
        """[(nome, titulo, estado)] com estado em "pendente", "atual", "feita", "pulada",
        "problema" ou "abortada"."""
        atual = NOMES_ETAPAS.index(self.etapa) if self.etapa in NOMES_ETAPAS else -1
        hold = self.pedido if self.pedido and self.pedido.get("modo") == "hold" else None
        saida = []
        for i, (nome, titulo) in enumerate(ETAPAS):
            if i > atual:
                estado = "pendente"
            elif i < atual:
                estado = "feita" if nome in self.etapas_vistas else "pulada"
            elif self.abortado or self.desfecho() == "desistiu":
                estado = "abortada"
            elif (hold and hold.get("codigo")) or (self.codigo not in (None, 0)):
                estado = "problema"
            elif self.codigo == 0 or (hold and hold.get("codigo") == 0):
                estado = "feita"
            else:
                estado = "atual"
            saida.append((nome, titulo, estado))
        return saida

    # ---- mensagens que saem
    def msg_ola(self):
        return {"tipo": "ola", "versao": VERSAO, "desde": self.ultimo}

    @staticmethod
    def msg_tchau():
        return {"tipo": "tchau"}

    def frase_confere(self, texto):
        """True se 'texto' e exatamente a frase do pedido aberto (como o executor, ignora espacos
        nas pontas). Sem pedido de frase aberto, sempre False."""
        p = self.pedido
        if not p or p.get("modo") not in ("confirmar", "frase") or not isinstance(p.get("frase"), str):
            return False
        return bool(p["frase"]) and isinstance(texto, str) and texto.strip() == p["frase"]

    def acoes(self):
        """Acoes que o pedido aberto aceita agora: subconjunto de continuar, abortar, encerrar."""
        p = self.pedido
        if not p or self.incompativel or self.codigo is not None or self.respondido == p.get("id"):
            return ()
        return {"confirmar": ("continuar", "abortar"), "frase": ("continuar", "abortar"),
                "hold": ("encerrar",)}.get(p.get("modo"), ())

    def chave_pedido(self):
        """(pid do executor, id do pedido) do pedido na tela; identifica o pedido entre executores."""
        return (self.pid, self.pedido.get("id")) if self.pedido else None

    def resposta(self, acao, texto="", id_pedido=None, chave=None):
        """Mensagem a enviar para 'acao', ou None se ela nao pode ser enviada agora.
          continuar  so com o texto igual a frase; manda a frase exata
          abortar    manda ABORTAR (em "confirmar": desiste sem gravar; em "frase": aborta em hold)
          encerrar   so em hold: encerra o executor e fecha o dispositivo
        id_pedido (ou chave = chave_pedido()) e o pedido que estava na tela quando a pessoa decidiu:
        se ja for outro pedido, ou outro executor, nada sai."""
        p = self.pedido
        if acao not in self.acoes() or (id_pedido is not None and id_pedido != p.get("id")):
            return None
        if chave is not None and tuple(chave) != self.chave_pedido():
            return None
        if acao == "continuar":
            if not self.frase_confere(texto):
                return None
            envio = p["frase"]
        elif acao == "abortar":
            envio = ABORTAR
        else:
            envio = ""
        return {"tipo": "resposta", "id": p["id"], "texto": envio}

    def marcar_enviada(self, msg):
        """A resposta saiu pelo socket: o pedido nao aceita outra ate o executor fecha-lo."""
        if self.pedido and msg.get("id") == self.pedido.get("id"):
            self.respondido = msg["id"]

    def conexao_caiu(self):
        """Sem conexao, nao da para saber se a resposta chegou: libera o pedido para reenviar
        (o executor ignora respostas a pedidos ja fechados)."""
        self.respondido = None

    # ---- mensagens que chegam
    def aplicar(self, m):
        if not isinstance(m, dict):
            return []
        tipo = m.get("tipo")
        if tipo == "ola":
            return self._ola(m)
        if self._esperando_ola or self.ola is None:
            return []  # sobra da conexao antiga, ou evento antes do "ola"
        seq = m.get("seq")
        if not isinstance(seq, int) or isinstance(seq, bool) or seq <= self.ultimo:
            return []  # repetido (reconexao) ou fora do protocolo
        self.ultimo = seq
        try:
            return getattr(self, "_ev_" + str(tipo), self._ev_desconhecido)(m)
        except (KeyError, TypeError, ValueError):
            return []

    def _ola(self, m):
        pid, total = m.get("pid"), m.get("seq")
        outro = self.ola is not None and (pid != self.pid or (isinstance(total, int) and total < self.ultimo))
        if outro:
            # outro executor (ou o mesmo, reiniciado): o que pedimos com "desde" nao serve
            self.zerar()
            self._esperando_ola = True
            return [("reiniciar", f"outro executor respondeu (pid {pid})")]
        self._esperando_ola = False
        self.ola, self.pid = m, pid
        self.incompativel = m.get("versao") != VERSAO
        efeitos = [("ola", m)]
        if self.incompativel:
            efeitos.append(self._linhas(m, f"== ATENCAO: o executor fala a versão {m.get('versao')} do protocolo e "
                                           f"esta janela a {VERSAO}. A janela só mostra o registro: atualize o "
                                           "aplicativo para poder responder.", "atencao"))
        return efeitos

    def _linhas(self, m, texto, marca=None):
        hora = ""
        if isinstance(m.get("t"), (int, float)):
            hora = time.strftime("%H:%M:%S ", time.localtime(m["t"]))
        novas = [(hora + l, classifica(l) if marca is None else marca) for l in str(texto).split("\n")]
        self.linhas.extend(novas)
        return ("linhas", novas)

    def _ev_log(self, m):
        return [self._linhas(m, m["texto"])]

    def _ev_etapa(self, m):
        nome = str(m["nome"])
        self.etapa = nome
        if nome not in self.etapas_vistas:
            self.etapas_vistas.append(nome)
        return [self._linhas(m, f"== etapa: {nome}", "etapa"), ("etapa", nome)]

    def _ev_pedido(self, m):
        if m.get("modo") not in ("confirmar", "frase", "hold") or not isinstance(m.get("id"), int):
            return [self._linhas(m, f"[pedido fora do protocolo] {m!r}", "atencao")]
        self.pedido, self.respondido = m, None
        if (m["modo"] == "hold" and m.get("codigo") == 0 and self.modo == "run"
                and "FIM. AGORA" in str(m.get("texto", ""))):
            self.fim_gravacao = True
        texto = f"[pedido {m['id']} {m['modo']}] {m.get('texto', '')}"
        if m.get("frase"):
            texto += f"\n  frase: {m['frase']}"
        return [self._linhas(m, texto, "hold" if m["modo"] == "hold" else "pedido"), ("pedido", m)]

    def _ev_resposta(self, m):
        p = self.pedido
        if p and p.get("id") == m.get("id"):
            if p["modo"] == "confirmar" and m.get("texto") != p.get("frase"):
                self.abortado = True
            elif p["modo"] == "frase" and m.get("texto") and m.get("texto") != p.get("frase"):
                self.abortado = True
        return [self._linhas(m, f"[resposta {m.get('id')}] {m.get('texto')!r}", "pedido"),
                ("resposta", m.get("id"), m.get("texto"))]

    def _ev_pedido_fechado(self, m):
        if self.pedido and self.pedido.get("id") == m.get("id"):
            self.pedido = self.respondido = None
        return [("pedido_fechado", m.get("id"))]

    def _ev_fim(self, m):
        self.codigo = m["codigo"] if isinstance(m["codigo"], int) else 1
        self.pedido = self.respondido = None
        return [self._linhas(m, f"== o executor terminou o fluxo: código {self.codigo} "
                                f"({significado_codigo(self.codigo)})", "etapa" if self.codigo == 0 else "erro"),
                ("fim", self.codigo)]

    def _ev_desconhecido(self, m):
        return []


# ---------------------------------------------------------------- conexao
def pastas_padrao():
    """Onde o executor cria o socket: o real primeiro, depois o da simulacao."""
    return ["/run/ig5236", f"/run/user/{os.getuid()}/ig5236"]


def caminho_socket(pasta):
    return os.path.join(pasta, "executor.sock")


def sondar(pasta, timeout=1.0):
    """Ha um executor respondendo em 'pasta'? Devolve o "ola" dele (dict) ou None. Pede "desde"
    um numero enorme para nao receber evento nenhum; nao responde nada nem manda tchau."""
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(caminho_socket(pasta))
        s.sendall((json.dumps({"tipo": "ola", "versao": VERSAO, "desde": 1 << 60}) + "\n").encode())
        linha = s.makefile("rb").readline(MAX_LINHA)
        m = json.loads(linha) if linha else None
        return m if isinstance(m, dict) and m.get("tipo") == "ola" else None
    except (OSError, ValueError):
        return None
    finally:
        s.close()


class Conexao:
    """Fala com o executor numa thread. O que chega vai para self.fila, como:
      ("estado", estado, detalhe)   estado em ESTADOS (abaixo)
      ("msg", dict, geracao)        mensagem do executor
    'geracao' numera as conexoes: reiniciar() e retomar() abrem uma geracao nova, e quem le a fila
    descarta as mensagens de geracoes antigas (ver atual()): um "ola" antigo, ainda na fila, nunca
    e aplicado depois de o estado ter sido zerado.
    'avisar()' e chamado (na thread da conexao) a cada item, para a interface agendar a leitura
    da fila na thread dela (GLib.idle_add). 'desde' e uma funcao que devolve o ultimo seq aplicado.

    Ao cair, tenta de novo a cada RECONEXAO segundos. Ao ver o "fim", manda "tchau" (de novo a
    cada reconexao, ate conseguir) e, quando o executor fecha, para ate retomar()."""

    ESTADOS = {
        "procurando": "Sem executor rodando",
        "conectado": "Conectado ao executor",
        "reconectando": "Conexão perdida; tentando de novo a cada 2 s (o executor segue sozinho)",
        "terminado": "O executor terminou",
        "parado": "Conexão encerrada",
    }

    def __init__(self, desde, pastas=None, avisar=None, intervalo=RECONEXAO):
        self.desde, self.avisar, self.intervalo = desde, avisar, intervalo
        self.pastas = list(pastas) if pastas else pastas_padrao()
        self.fila = queue.SimpleQueue()
        self.lock = threading.Lock()
        self.sock = None
        self.estado = "procurando"
        self.geracao = 0             # muda a cada reiniciar()/retomar()
        self.desde_enviado = None    # o "desde" do ultimo "ola" (para os testes e o diagnostico)
        self.pasta = None            # pasta do executor a que estamos (ou estivemos) ligados
        self._acorda = threading.Event()
        self._parar = False
        self._pausado = False
        self._ja_conectou = False
        self._fim = False            # vimos o "fim" deste executor
        self._tchau = False          # o "tchau" saiu
        self.thread = None

    # ---- chamados pela interface
    def iniciar(self):
        self.thread = threading.Thread(target=self._roda, name="conexao-executor", daemon=True)
        self.thread.start()

    def enviar(self, msg):
        with self.lock:
            if self.sock is None:
                return False
            try:
                self.sock.sendall((json.dumps(msg, ensure_ascii=False) + "\n").encode())
                return True
            except OSError:
                return False

    def acordar(self):
        """Tenta conectar agora, sem esperar o intervalo."""
        self._acorda.set()

    def atual(self, item):
        """A mensagem ("msg", dict, geracao) e da conexao em vigor? (estados valem sempre)"""
        return item[0] != "msg" or item[2] == self.geracao

    def reiniciar(self):
        """Derruba a conexao atual; a thread reconecta em seguida (com o "desde" novo). O que a
        conexao antiga ja pos na fila, ou ainda puser, fica com a geracao antiga e e descartado."""
        self._ja_conectou = self._fim = self._tchau = False
        self._derruba(nova_geracao=True)
        self._acorda.set()

    def retomar(self):
        """Depois de um executor terminado: volta a procurar o proximo."""
        self._ja_conectou = self._fim = self._tchau = False
        with self.lock:
            self.geracao += 1
        self._pausado = False
        self._acorda.set()

    def parar(self):
        """So fecha esta ponta do socket. O executor nao e avisado nem encerrado."""
        self._parar = True
        self._derruba()
        self._acorda.set()

    # ---- thread
    def _derruba(self, nova_geracao=False):
        with self.lock:
            if nova_geracao:
                self.geracao += 1
            s = self.sock
        if s is not None:
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def _poe(self, *item):
        self.fila.put(item)
        if self.avisar:
            try:
                self.avisar()
            except Exception:
                pass

    def _estado(self, estado, detalhe=""):
        self.estado = estado
        self._poe("estado", estado, detalhe)

    def _conecta(self):
        for pasta in self.pastas:
            if not os.path.exists(caminho_socket(pasta)):
                continue
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                s.connect(caminho_socket(pasta))
                return s, pasta
            except OSError:
                s.close()
        return None, None

    def _roda(self):
        self._estado("procurando")
        while not self._parar:
            if self._pausado:
                self._acorda.wait()
                self._acorda.clear()
                if not self._pausado and not self._parar:
                    self._estado("procurando")
                continue
            s, pasta = self._conecta()
            if s is None:
                if self._fim:  # terminou e ja saiu (com ou sem o nosso tchau)
                    self._pausado = True
                    self._estado("terminado")
                    continue
                esperado = "reconectando" if self._ja_conectou else "procurando"
                if self.estado != esperado:
                    self._estado(esperado)
                self._acorda.wait(self.intervalo)
                self._acorda.clear()
                continue
            self._le(s, pasta)
            if self._parar:
                break
            if self._fim and self._tchau:
                self._pausado = True
                self._estado("terminado")
            else:
                self._estado("reconectando" if self._ja_conectou or self._fim else "procurando")
                self._acorda.wait(self.intervalo)  # reiniciar() e acordar() encurtam a espera
                self._acorda.clear()
        self._estado("parado")

    def _insiste_tchau(self, s, vezes=40, pausa=0.5):
        """O executor so aceita o "tchau" depois de registrar o proprio fim, e o nosso pode chegar
        um instante antes: repete ate ele fechar a conexao (ou desistir, apos 20 s)."""
        for _ in range(vezes):
            time.sleep(pausa)
            with self.lock:
                if self.sock is not s:
                    return
            if not self.enviar({"tipo": "tchau"}):
                return

    def _le(self, s, pasta):
        with self.lock:
            self.sock = s
            geracao = self.geracao  # tudo que esta conexao ler leva este numero
        try:
            desde = int(self.desde())
            if geracao != self.geracao or not self.enviar({"tipo": "ola", "versao": VERSAO, "desde": desde}):
                return
            self.desde_enviado = desde
            self.pasta, self._ja_conectou = pasta, True
            self._estado("conectado", pasta)
            if self._fim and not self._tchau:
                self._tchau = self.enviar({"tipo": "tchau"})
            f = s.makefile("rb")
            while not self._parar:
                linha = f.readline(MAX_LINHA + 1)
                if not linha or len(linha) > MAX_LINHA:
                    return
                try:
                    m = json.loads(linha)
                except ValueError:
                    continue
                if not isinstance(m, dict):
                    continue
                self._poe("msg", m, geracao)
                if m.get("tipo") == "fim" and geracao == self.geracao:
                    self._fim = True
                    self._tchau = self.enviar({"tipo": "tchau"})
                    threading.Thread(target=self._insiste_tchau, args=(s,), name="tchau", daemon=True).start()
        except OSError:
            pass
        finally:
            with self.lock:
                self.sock = None
            try:
                s.close()
            except OSError:
                pass


# ---------------------------------------------------------------- simulacao
def comando_simulacao(modo, cenario, escala, pasta=None, logs=None, espera_fim=None, python=None):
    """Linha de comando do executor em modo simulacao (sem root, sem SSD). Recusa o que nao for
    simulacao: a gravacao real nao e lancada pela janela nesta versao."""
    if modo not in ("check", "run"):
        raise ValueError(f"modo inválido: {modo!r}")
    if not isinstance(cenario, str) or not cenario or cenario.startswith("-"):
        raise ValueError("escolha um cenário de simulação")
    escala = float(escala)
    if not (ESCALA_MIN <= escala <= ESCALA_MAX):
        raise ValueError(f"escala fora de {ESCALA_MIN} a {ESCALA_MAX}")
    cmd = [python or sys.executable, "-B", "-I", os.path.join(TOOLS, "executor.py"),
           "--modo", modo, "--simular", cenario, "--escala", f"{escala:g}"]
    if pasta:
        cmd += ["--pasta", pasta]
    if logs:
        cmd += ["--logs", logs]
    if espera_fim is not None:
        cmd += ["--espera-fim", f"{float(espera_fim):g}"]
    return cmd


def lancar_simulacao(modo, cenario, escala, **kw):
    """Lanca o executor simulado em sessao propria (start_new_session): ele nao morre se a janela
    fechar. Devolve (processo, arquivo_de_erros); o arquivo guarda o que o executor disser antes
    de abrir o socket (ex.: "ja existe um executor rodando")."""
    cmd = comando_simulacao(modo, cenario, escala, **kw)
    erros = tempfile.TemporaryFile()
    proc = subprocess.Popen(cmd, cwd=ROOT, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=erros, start_new_session=True)
    return proc, erros


def erro_de_lancamento(proc, erros):
    """Se o executor lancado ja saiu, devolve o texto do erro; senao None."""
    if proc.poll() is None:
        return None
    try:
        erros.seek(0)
        texto = erros.read(8192).decode("utf-8", "replace").strip()
    except (OSError, ValueError):
        texto = ""
    return texto or f"o executor saiu com o código {proc.returncode}"




# ---------------------------------------------------------------- acoes com root (pkexec)
# A janela nunca roda nada como root por conta propria: chama tools/acoes_root.py pelo pkexec, que
# mostra a janela de senha do sistema. Sempre sem shell e so com as acoes e opcoes abaixo.
PKEXEC = "pkexec"
PYTHON_ROOT = "/usr/bin/python3"
ACOES_ROOT = ("iommufd", "preparar", "desfazer", "executor", "estado", "dependencias", "smart", "apst", "f3", "nome")
ACOES_USUARIO = ("baixar-upstream", "baixar-firmware", "importar-firmware", "verificar-firmware", "relatorio-pos")
MODOS_F3 = ("rapido", "completo", "velocidade")  # o ComboRow usa so os dois primeiros
ID_ROM = "1dbe:5636"
FRASE_PRONTO = "ESTOU PRONTO"
PASTA_REAL = "/run/ig5236"
_HEX = "0123456789abcdef"

# Os avisos mostrados antes de lancar a gravacao real (os mesmos do fluxo de terminal).
AVISOS_RUN = (
    "TODOS OS DADOS DO SSD SERÃO APAGADOS. Não há como desfazer.",
    "Fique ao lado do PC por uns 10 minutos, até o fim.",
    "Não deixe o PC suspender nem desligar. Notebook: na tomada. Desktop: no-break, se tiver.",
    "Pode fechar esta janela sem estragar nada (o executor segue sozinho), mas só ela mostra as perguntas.",
    "Se aparecer “hold” (o executor segurando o dispositivo), leia a mensagem antes de encerrar.",
    "O dissipador do SSD está no lugar?",
)


def dev_valido(dev):
    """Endereco PCI completo, como 0000:01:00.0 (o mesmo formato que o acoes_root.py aceita)."""
    if not isinstance(dev, str) or len(dev) != 12:
        return False
    return (all(c in _HEX for c in dev[0:4] + dev[5:7] + dev[8:10]) and dev[4] == ":" and dev[7] == ":"
            and dev[10] == "." and dev[11] in "01234567")


def comando_root(acao, dev=None, modo=None, uid=None, aceitar_id=False, multiverse=False, confirmar=None,
                 pkexec=PKEXEC, instalado=None, helper=None, voltar=False, nome=None):
    """Linha de comando (lista, sem shell) de uma acao com root, pelo pkexec. Instalado pelo
    pacote, o alvo e o programa unico da politica polkit (caminhos.ROOT_HELPER, sem python na
    linha); do repositorio, /usr/bin/python3 -B -I tools/acoes_root.py. "estado" nao precisa de
    root e sai sem pkexec. Levanta ValueError para o que nao e permitido."""
    if acao not in ACOES_ROOT:
        raise ValueError(f"ação desconhecida: {acao!r}")
    if INSTALADO if instalado is None else instalado:
        base = [helper or ROOT_HELPER, acao]
    else:  # -I: modo isolado do Python (ignora PYTHON* do ambiente e a pasta do usuario)
        base = [PYTHON_ROOT, "-B", "-I", os.path.join(TOOLS, "acoes_root.py"), acao]
    if confirmar is not None and acao != "f3":
        raise ValueError("o nome do disco só entra no teste do disco")
    if aceitar_id and acao != "preparar":
        raise ValueError("aceitar o ID só existe ao ligar o SSD ao VFIO")
    if nome is not None:
        if not (acao == "nome" or (acao == "executor" and modo == "run")) or voltar:
            raise ValueError("o nome escolhido só vai na recuperação ou na troca de nome")
        if not (isinstance(nome, (tuple, list)) and len(nome) == 2 and oem.nome_valido(*nome)):
            raise ValueError("nome inválido: sem acentos, modelo até 40 caracteres e série até 20")
    if voltar and acao != "nome":
        raise ValueError("voltar ao nome anterior só existe na troca de nome")
    if multiverse and acao != "dependencias":
        raise ValueError("o multiverse só existe na instalação dos programas")
    if acao == "estado":
        return base
    if acao == "dependencias":
        return [pkexec] + base + (["--multiverse"] if multiverse else [])
    if acao in ("iommufd", "apst"):
        return [pkexec] + base
    if not dev_valido(dev):
        raise ValueError(f"endereço PCI inválido: {dev!r}")
    if acao == "executor":
        if modo not in ("check", "run"):
            raise ValueError(f"modo inválido: {modo!r}")
        uid = os.getuid() if uid is None else uid
        if not isinstance(uid, int) or isinstance(uid, bool) or uid <= 0:
            raise ValueError("a janela roda sem root: o uid de quem conecta não pode ser 0")
        base += ["--modo", modo, "--dev", dev, "--uid", str(uid)]
        if nome is not None:
            base += ["--modelo", nome[0], "--serie", nome[1]]
    elif acao == "f3":
        if modo not in MODOS_F3:
            raise ValueError(f"modo do teste inválido: {modo!r}")
        if not isinstance(confirmar, str) or not RE_DISCO.fullmatch(confirmar):
            raise ValueError("o nome do disco a apagar precisa ser digitado (por exemplo, nvme1n1)")
        uid = os.getuid() if uid is None else uid
        if not isinstance(uid, int) or isinstance(uid, bool) or uid <= 0:
            raise ValueError("a janela roda sem root: o uid não pode ser 0")
        base += ["--dev", dev, "--modo", modo, "--confirmar", confirmar, "--uid", str(uid)]
    else:
        base += ["--dev", dev]
        if aceitar_id:
            base.append("--aceitar-id")
        if voltar:
            base.append("--voltar")
        if nome is not None:
            base += ["--modelo", nome[0], "--serie", nome[1]]
    return [pkexec] + base


def comando_usuario(acao, rar=None):
    """Linha de comando (lista, sem shell) de uma acao SEM root do tools/acoes_usuario.py."""
    if acao not in ACOES_USUARIO:
        raise ValueError(f"ação desconhecida: {acao!r}")
    base = [PYTHON_ROOT, "-B", "-I", os.path.join(TOOLS, "acoes_usuario.py"), acao]
    if acao == "importar-firmware":
        if not isinstance(rar, str) or not os.path.isabs(rar) or "\n" in rar or "\0" in rar:
            raise ValueError("escolha o arquivo de firmware (.rar)")
        return base + ["--rar", rar]
    if rar is not None:
        raise ValueError("o arquivo .rar só entra na importação do firmware")
    return base


def ler_saida_root(saida, codigo):
    """Interpreta a saida do acoes_root.py: linhas de log e, por ultimo, UMA linha JSON.
    Devolve {"ok", "cancelado", "mensagem", "log": [linhas], "dados": dict}.
    Codigo 126/127 = a pessoa cancelou a senha (ou nao ha pkexec): nao e erro do SSD."""
    linhas = [l for l in (saida or "").splitlines() if l.strip()]
    dados = None
    if linhas:
        try:
            dados = json.loads(linhas[-1])
        except ValueError:
            dados = None
        if isinstance(dados, dict) and isinstance(dados.get("ok"), bool):
            linhas = linhas[:-1]
        else:
            dados = None
    if codigo in (126, 127) and dados is None:
        return {"ok": False, "cancelado": True, "log": linhas, "dados": {},
                "mensagem": "A senha foi cancelada (ou o pkexec não está instalado). Nada foi feito."}
    if dados is None:
        return {"ok": False, "cancelado": False, "log": linhas, "dados": {},
                "mensagem": f"A ação terminou com o código {codigo} sem dizer o resultado."
                            + (f" Última linha: {linhas[-1]}" if linhas else "")}
    ok = dados["ok"] and codigo == 0
    return {"ok": ok, "cancelado": False, "log": linhas, "dados": dados,
            "mensagem": str(dados.get("mensagem") or ("Feito." if ok else "A ação falhou."))}


def comando_empacotar(sem_firmware=False):
    """Gera o pacote .deb do aplicativo (sem root); a ultima linha da saida e um JSON com "arquivo"."""
    return [PYTHON_ROOT, "-B", "-I", os.path.join(TOOLS, "empacotar.py")] + (["--sem-firmware"] if sem_firmware else [])


def comando_instalar_pacote(arquivo, pkexec=PKEXEC):
    """Instala (com senha) o pacote que comando_empacotar gerou. So aceita um caminho absoluto de
    um arquivo .deb que existe: nada que possa virar opcao ou nome de pacote de outro lugar."""
    if (not isinstance(arquivo, str) or not os.path.isabs(arquivo) or not arquivo.endswith(".deb")
            or any(c in arquivo for c in "\n\r\0") or os.path.normpath(arquivo) != arquivo):
        raise ValueError("o pacote a instalar precisa ser um arquivo .deb com caminho completo")
    if not os.path.isfile(arquivo):
        raise ValueError("o pacote gerado não foi encontrado")
    return [pkexec, APT, "install", "-y", "--reinstall", arquivo]


def falta_firmware_no_pacote(r):
    """O pacote nao saiu porque o firmware ainda nao foi obtido? (da para gerar sem ele)"""
    if r.get("ok") or r.get("cancelado") or r.get("tempo_esgotado"):
        return False
    return "firmware" in " ".join([str(r.get("mensagem") or "")] + list(r.get("log") or ())).casefold()


def rodar_acao(cmd, ao_linha=None, timeout=None, matar=True, sem_json=False):
    """Roda um comando de comando_root()/comando_usuario() (chame numa thread). Cada linha de log
    vai para ao_linha(texto) assim que sai; devolve ler_saida_root() com mais "tempo_esgotado".
    Nunca levanta. No tempo esgotado, com matar=False o programa NAO e morto (uma instalacao pela
    metade seria pior): a espera so e abandonada."""
    r = {"ok": False, "cancelado": False, "log": [], "dados": {}, "tempo_esgotado": False}
    erros = tempfile.TemporaryFile()
    try:
        proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=erros,
                                text=True, errors="replace", cwd=ROOT, start_new_session=True)
    except FileNotFoundError:
        erros.close()
        return dict(ler_saida_root("", 127), tempo_esgotado=False)
    except OSError as e:
        erros.close()
        return dict(r, mensagem=f"Não consegui iniciar a ação: {e}")
    linhas, fila = [], queue.Queue()

    def recolhe():  # espera o programa sair (sem mata-lo) e fecha o que ficou aberto
        try:
            proc.wait()
        finally:
            proc.stdout.close()
            erros.close()

    def leitor():
        try:
            for linha in proc.stdout:
                fila.put(linha.rstrip("\n"))
        except (OSError, ValueError):
            pass
        fila.put(None)

    threading.Thread(target=leitor, name="saida-da-acao", daemon=True).start()
    limite = None if timeout is None else time.monotonic() + timeout
    while True:
        try:
            linha = fila.get(timeout=None if limite is None else max(0.0, limite - time.monotonic()))
        except queue.Empty:
            if matar:
                try:
                    proc.kill()
                except OSError:
                    pass
            threading.Thread(target=recolhe, name="recolhe-acao", daemon=True).start()
            return dict(r, tempo_esgotado=True, log=[l for l in linhas if l.strip()],
                        mensagem="A ação demorou mais que o esperado e a espera foi encerrada.")
        if linha is None:
            break
        linhas.append(linha)
        if ao_linha and linha.strip() and not linha.lstrip().startswith("{"):
            try:
                ao_linha(linha)
            except Exception:
                pass
    try:
        codigo = proc.wait(timeout=30)
    except subprocess.TimeoutExpired:
        codigo = 1
    try:
        erros.seek(0)
        extra = erros.read(4096).decode("utf-8", "replace").splitlines()
    except (OSError, ValueError):
        extra = []
    if proc.returncode is None:
        threading.Thread(target=recolhe, name="recolhe-acao", daemon=True).start()
    else:
        proc.stdout.close()
        erros.close()
    r = dict(ler_saida_root("\n".join(linhas), codigo), tempo_esgotado=False)
    if sem_json and not r["dados"] and not r["cancelado"]:  # programa do sistema: vale o codigo de saida
        r.update(ok=codigo == 0, mensagem="Feito." if codigo == 0 else
                 f"Não deu certo (código {codigo})." + (f" Última linha: {r['log'][-1]}" if r["log"] else ""))
    if not r["ok"] and not r["cancelado"]:
        r["log"] = r["log"] + [l for l in extra if l.strip()]
    return r


SEM_REDE = ("could not resolve", "temporary failure", "network is unreachable", "failed to connect",
            "connection timed out", "sem rede", "sem internet", "falha temporária", "não foi possível resolver")


def resultado_simples(r, descricao):
    """(tipo, titulo, texto) para mostrar o resultado de uma acao em linguagem simples.
    tipo: "ok", "cancelado" (senha), "tempo", "rede" ou "erro"."""
    if r.get("ok"):
        return "ok", f"{descricao}: feito", r.get("mensagem") or "Concluído."
    if r.get("cancelado"):
        return ("cancelado", f"{descricao}: não foi feito",
                "A senha não foi informada (ou o sistema não tem o pedido de senha gráfico). Nada foi alterado. "
                "Você pode tentar de novo quando quiser.")
    if r.get("tempo_esgotado"):
        return ("tempo", f"{descricao}: demorou demais",
                "A ação não terminou no tempo esperado. Espere um pouco, confira o Diagnóstico e tente de novo.")
    tudo = " ".join([str(r.get("mensagem") or "")] + [str(l) for l in r.get("log") or []]).casefold()
    if any(p in tudo for p in SEM_REDE):
        return ("rede", f"{descricao}: sem internet",
                "Parece que o computador está sem acesso à internet. Confira a conexão e tente de novo.")
    return "erro", f"{descricao}: não deu certo", r.get("mensagem") or "A ação falhou."


def situacao_dispositivo(d):
    """O que a janela oferece para um dispositivo de diagnostico.dispositivos():
      {"dev", "titulo", "detalhe", "pronto" (no vfio-pci, com cdev: da para o check),
       "acoes": subconjunto de ("preparar", "desfazer"), "aceitar_id" (ID diferente do ROM mode),
       "bloqueio": texto se "preparar" nao pode (disco montado), "estado": frase curta}"""
    titulo, detalhe = descreve_dispositivo(d)
    dev = d.get("endereco") if isinstance(d, dict) else None
    s = {"dev": dev, "titulo": titulo, "detalhe": detalhe, "pronto": False, "acoes": (),
         "aceitar_id": False, "bloqueio": "", "estado": ""}
    if not dev_valido(dev):
        s["estado"] = "Endereço PCI não reconhecido."
        return s
    s["aceitar_id"] = d.get("id") != ID_ROM
    if d.get("travado"):
        s["estado"] = ("Firmware travado: o SSD não ficou pronto ao ligar e não está em ROM mode. Corte a energia e "
                       "verifique de novo; se continuar assim, use o jumper do ROM mode (veja Como fazer o jumper).")
        return s  # sem "Preparar": nao ha o que preparar
    if d.get("driver") == "vfio-pci":
        s["acoes"] = ("desfazer",)
        s["pronto"] = bool(d.get("cdev")) and d.get("cdev_existe") is not False
        s["estado"] = ("Ligado ao VFIO: pronto para o check." if s["pronto"]
                       else "Ligado ao VFIO, mas sem o cdev (/dev/vfio/devices): veja o Diagnóstico.")
    else:
        s["acoes"] = ("preparar",)
        if d.get("montado") or d.get("montagens_conferidas") is False:
            s["bloqueio"] = ("Este disco tem partição montada: desmonte antes." if d.get("montado")
                             else "Não consegui conferir se há partição montada.")
        driver = d.get("driver") or "nenhum"
        s["estado"] = f"No driver “{driver}”: precisa ser ligado ao VFIO antes do check."
        if s["aceitar_id"]:
            s["estado"] += f" ATENÇÃO: o ID {d.get('id')} não é o do ROM mode ({ID_ROM})."
    return s


RE_IDENT = re.compile(r"\[inicio\] SN='([^']*)' MN='([^']*)'(?: FR='([^']*)')?")


def identidade_do_check(linhas):
    """(serial, modelo, firmware) lidos pelo check, ou None. 'linhas' sao as do Modelo: (texto, marca)."""
    for texto, _ in linhas:
        m = RE_IDENT.search(texto)
        if m:
            return m.group(1), m.group(2), m.group(3) or ""
    return None


def check_travado(linhas):
    """O check nao conseguiu nem ligar o controlador (CC.EN=1 sem CSTS.RDY): firmware travado."""
    return any("enable -> timeout" in t or "sem identidade no inicio" in t for t, _ in linhas)


def estado_do_check(linhas):
    """O que o check viu: "rom" (ROM mode), "programmer" (parado no programmer: o fluxo tambem
    aceita), "saudavel" (nenhum dos dois: nada a recuperar) ou None (o check nao chegou la)."""
    textos = [t for t, _ in linhas]
    if any("ROM mode: True" in t for t in textos):
        return "rom"
    if not any("ROM mode: False" in t for t in textos):
        return None
    ident = identidade_do_check(linhas)
    # a mesma regra de guided_flash.prog_parado: serial SSD-DRAM...-V
    if (ident and ident[0].startswith("SSD-DRAM") and ident[0].endswith("-V")) \
            or any(re.search(r"prog_parado\W+True", t) for t in textos):
        return "programmer"
    return "saudavel"


class RegraRun:
    """A gravacao real so e oferecida depois de um check, LANCADO POR ESTA JANELA nesta sessao,
    que terminou com codigo 0 no MESMO dispositivo (o "ola" do executor diz qual) e viu o SSD em
    ROM mode ou parado no programmer. Qualquer mudanca no dispositivo (ligar/devolver driver) ou
    um run lancado derruba a liberacao. Um check de outra sessao nunca libera nada."""

    def __init__(self):
        self.pendente = None   # dispositivo do check em andamento
        self.liberado = None   # dispositivo com check ok
        self.visto = None      # ultimo resultado: (dev, "rom"|"programmer"|"saudavel"|"falhou")
        self.ident = None      # (serial, modelo, firmware) lidos no check liberado

    def check_lancado(self, dev):
        self.pendente, self.liberado, self.visto, self.ident = dev, None, None, None

    def fim(self, modelo):
        """Chame quando o modelo recebe o "fim". Devolve True se liberou o run."""
        dev, self.pendente = self.pendente, None
        if not dev or modelo.modo != "check" or modelo.simulacao:
            return False
        ola = modelo.ola or {}
        if ola.get("dev") != dev:
            self.visto = (dev, "falhou")
            return False
        estado = estado_do_check(modelo.linhas) if modelo.codigo == 0 else None
        if estado is None and check_travado(modelo.linhas):
            estado_visto = "travado"
        else:
            estado_visto = estado or "falhou"
        self.visto = (dev, estado_visto)
        if estado in ("rom", "programmer"):
            self.liberado, self.ident = dev, identidade_do_check(modelo.linhas)
            return True
        return False

    def invalidar(self):
        self.pendente = self.liberado = self.visto = self.ident = None

    def pode(self, dev):
        return bool(dev) and dev_valido(dev) and dev == self.liberado

    def motivo(self, dev):
        if self.pode(dev):
            if self.visto and self.visto[1] == "programmer":
                return ("Verificação concluída: o SSD está parado no meio de uma recuperação anterior "
                        "(programmer). Pode recuperar: o processo continua de onde parou.")
            return "Verificação concluída: o SSD está em ROM mode. Pode recuperar."
        if self.visto and self.visto[0] == dev:
            if self.visto[1] == "travado":
                return ("Este SSD não ficou pronto: o firmware dele trava ao iniciar e ele não está em ROM mode. "
                        "Nada foi gravado. Corte a energia (tire da tomada por 30 s) e verifique de novo; se "
                        "continuar assim, force o ROM mode com o jumper (veja Como fazer o jumper).")
            if self.visto[1] == "saudavel":
                return ("Este SSD NÃO está em ROM mode: ele parece saudável e não há o que recuperar. "
                        "Nada foi gravado. Se for o disco errado, escolha outro.")
            return "A verificação não terminou bem. Veja o registro, confira o Diagnóstico e verifique de novo."
        if self.liberado and dev != self.liberado:
            return f"A verificação foi feita em {self.liberado}, não neste SSD. Verifique este primeiro."
        return "Primeiro faça a verificação: ela só lê, não grava nada."

    def run_lancado(self):
        self.invalidar()


def pronto_confere(texto):
    return isinstance(texto, str) and texto.strip() == FRASE_PRONTO


# ---------------------------------------------------------------- assistente e ilustracoes
ILUSTRACOES = os.path.join(TOOLS, "ilustracoes")
# nome do arquivo -> descricao (texto alternativo, para leitores de tela)
ILUSTRACAO = {
    "ssd-slot.svg": "SSD M.2 encaixado no slot da placa-mãe; adaptador USB não serve.",
    "rom-mode.svg": "SSD travado em ROM mode (aparece como MN-5236 com só 2 GB) comparado com o SSD recuperado.",
    "etapas.svg": "Caminho da recuperação: loader, programmer, conferência da memória e gravação final.",
    "nao-feche.svg": "Durante a gravação: fique por perto, não suspenda e não desligue o computador.",
    "corte-energia.svg": "No fim: desligue o computador, desligue a chave da fonte e espere 30 segundos.",
    "jumper.svg": "Esquema do jumper do ROM mode: com o computador fora da tomada, um fio liga dois pontos de teste "
                  "da placa do SSD; no fim, o jumper é tirado antes do corte de energia.",
}

# O que dizer em cada etapa, em linguagem simples: nome -> (titulo curto, explicacao)
EXPLICA_ETAPA = {
    "verificacao": ("Conferindo os arquivos", "Os arquivos de firmware são conferidos pelo hash. Nada é enviado ao SSD."),
    "identificacao": ("Identificando o SSD", "O executor abre o dispositivo e lê a identidade dele. Só leitura."),
    "loader": ("Gravando o loader", "Primeira parte do firmware. Depois do envio, o SSD pode levar mais de um "
                                    "minuto para responder: é normal, não é travamento."),
    "programmer": ("Gravando o programmer", "Segunda parte, enviada logo depois do loader, sem pausa."),
    "ddr_mpinfo": ("Conferindo a memória (NAND)", "O programmer treina a DRAM e informa o fabricante da NAND, que "
                                                  "precisa combinar com o pacote de firmware."),
    "confirmacao_destrutiva": ("Esperando a sua confirmação final", "Daqui em diante não há volta. O executor "
                               "mantém o SSD ativo enquanto você lê."),
    "destrutiva": ("Apagando e gravando o rdisk", "Etapa sem volta: o firmware definitivo está sendo gravado. "
                                                  "Não desligue nem suspenda o PC."),
    "finalizacao": ("Finalizando", "Últimos ajustes e conferência. No fim, o firmware só ativa com o corte de energia."),
}


DESFECHOS = {
    "concluida": ("Gravação concluída", "Falta só o corte de energia: siga a página Pós-recuperação."),
    "desistiu": ("Você desistiu: nada foi gravado", "O SSD continua como estava. Você pode recomeçar quando quiser."),
    "parcial": ("Gravado, mas a finalização falhou", "O firmware principal foi gravado, mas os últimos ajustes "
                "falharam. Guarde o registro e faça o corte de energia."),
    "falhou": ("Não terminou bem", "Veja o registro para entender o que houve. Nada mais será feito sozinho."),
    "check_rom": ("Verificação concluída: SSD em ROM mode", "Nada foi gravado. O próximo passo é recuperar."),
    "check_programmer": ("Verificação concluída: SSD parado no programmer",
                         "Nada foi gravado. A recuperação pode continuar de onde parou."),
    "check_saudavel": ("Este SSD não está em ROM mode", "Ele parece saudável: não há o que recuperar. Nada foi gravado."),
    "check_travado": ("O SSD não ficou pronto (firmware travado)",
                      "Nada foi gravado. Ele não está em ROM mode, e este aplicativo só recupera a partir desse modo. "
                      "Corte a energia (desligue, tire da tomada por 30 segundos e ligue) e verifique de novo. "
                      "Se continuar assim, force o ROM mode com o jumper na placa do SSD: o botão Como fazer o "
                      "jumper mostra o passo a passo."),
}


def progresso(modelo):
    """(fracao de 0 a 1, titulo, explicacao) para o indicador do assistente."""
    desfecho = modelo.desfecho()
    if desfecho:
        titulo, texto = DESFECHOS[desfecho]
        if desfecho == "falhou":
            texto = significado_codigo(modelo.codigo).capitalize() + ". " + texto
        return 1.0, titulo, texto
    p = modelo.pedido
    if p and p.get("modo") == "hold":
        if p.get("codigo") == 0 and modelo.fim_gravacao:
            return 1.0, "Gravação concluída: falta o corte de energia", "Leia a mensagem, clique em Concluir e corte a energia."
        return (_fracao(modelo), "Parado: o executor está segurando o dispositivo",
                "Algo não saiu como esperado. Leia a mensagem antes de encerrar.")
    if modelo.etapa in EXPLICA_ETAPA:
        return (_fracao(modelo),) + EXPLICA_ETAPA[modelo.etapa]
    return 0.0, "Iniciando", "Esperando o executor começar."


def _fracao(modelo):
    etapas = NOMES_ETAPAS[:2] if modelo.modo == "check" else NOMES_ETAPAS
    if modelo.etapa not in etapas:
        return 0.0
    return (etapas.index(modelo.etapa) + 0.5) / len(etapas)


def tela_recuperacao(modelo, tela):
    """Tela do assistente a mostrar: com um executor conhecido, sempre "fluxo"; senao a tela em
    que a pessoa estava ("inicio", "simulacao", "dispositivo" ou "avisos")."""
    if modelo.ola is not None:
        return "fluxo"
    return tela if tela in ("inicio", "simulacao", "dispositivo", "avisos") else "inicio"


# ---------------------------------------------------------------- do diagnostico para os botoes
# item do diagnostico -> acao que o resolve (a janela poe um botao). O resto e so orientacao.
ACAO_DO_ITEM = {
    "programas": "dependencias",
    "interface": "dependencias",
    "upstream": "baixar-upstream",
    "firmware": "baixar-firmware",
    "iommufd": "iommufd",
    # "driver" nao tem botao aqui: o certo depende do caso (preparar, devolver ou cortar a energia) e
    # o detalhe do diagnostico ja diz qual; os botoes certos ficam na linha de cada SSD.
}
ROTULO_ACAO = {
    "dependencias": "Instalar os programas",
    "baixar-upstream": "Baixar o projeto de base",
    "baixar-firmware": "Baixar e conferir o firmware",
    "importar-firmware": "Escolher um arquivo que já tenho…",
    "iommufd": "Ativar",
    "preparar": "Preparar o SSD",
}
# Orientacao em linguagem simples, sem comando, para o que nao tem acao automatica.
ORIENTACAO = {
    "kernel": "Este sistema é antigo demais. Use uma versão mais nova (por exemplo, Ubuntu 24.04 ou mais "
              "recente), que pode rodar de um pendrive, sem instalar.",
    "iommu": "Ligue o IOMMU na configuração da placa-mãe (BIOS/UEFI): em AMD, “IOMMU” ou “AMD-Vi” e “SVM”; "
             "em Intel, “VT-d”. Depois ligue o computador de novo e verifique outra vez.",
    "vfio_cdev": "O sistema não tem um recurso necessário (VFIO). Use uma versão mais nova (por exemplo, "
                 "Ubuntu 24.04 ou mais recente), que pode rodar de um pendrive.",
    "dispositivo": "Desligue o computador, encaixe o SSD num slot M.2 da placa-mãe (ou num adaptador PCIe para "
                   "M.2) e ligue de novo. Adaptador USB não serve.",
    "montagem": "O SSD está em uso pelo sistema. Feche o que estiver usando o disco e desmonte-o no gerenciador "
                "de arquivos. Se ele for o disco do sistema, inicie o computador por outro disco ou por um pendrive.",
    "secure_boot": "Desligue o Secure Boot na configuração da placa-mãe (BIOS/UEFI) durante a recuperação. "
                   "Pode ligar de novo depois.",
    "energia": "Ligue o notebook na tomada e não deixe o computador suspender durante a recuperação.",
    "python": "Atualize o sistema: a versão do Python é antiga demais para este aplicativo.",
}


def acao_do_item(item):
    """Acao (chave de ROTULO_ACAO) que resolve um item com problema, ou None."""
    if not isinstance(item, dict) or item.get("estado") not in ("aviso", "erro"):
        return None
    return ACAO_DO_ITEM.get(item.get("id"))


def orientacao_do_item(item):
    """Texto de orientacao (sem comandos) para um item com problema e sem acao automatica; "" se
    nao ha o que dizer."""
    if not isinstance(item, dict) or item.get("estado") not in ("aviso", "erro") or acao_do_item(item):
        return ""
    if item.get("id") == "iommu" and item.get("estado") == "aviso":
        return ""  # IOMMU ligado, mas o SSD divide o grupo: o detalhe ja manda trocar de slot
    return ORIENTACAO.get(item.get("id"), "")


URL_FIRMWARE = "https://www.usbdev.ru/files/innogrit/ig5236mputility/"
ARQUIVO_FIRMWARE = "netac_3.S.J.11_external.rar"
TAMANHO_FIRMWARE = 51530689
TEXTO_FIRMWARE = (
    f"Baixe o arquivo {ARQUIVO_FIRMWARE} " + f"({TAMANHO_FIRMWARE:,} bytes)".replace(",", ".") + " na página que vai "
    "abrir no navegador. É um site de terceiros: baixe só esse arquivo e NÃO execute nenhum programa (.exe) que "
    "venha junto. Depois escolha o arquivo baixado aqui: o aplicativo tira dele só os três arquivos de firmware "
    "e confere cada um.")
PORQUE_FIRMWARE = ("O firmware é da fabricante e não vem no aplicativo distribuído: ele é baixado da fonte e "
                   "conferido, arquivo por arquivo. (O pacote gerado neste computador já pode trazê-lo.)")

# Passos da Preparacao, na ordem: (id, titulo, explicacao, itens do diagnostico, acao)
PASSOS_PREPARACAO = (
    ("dependencias", "Instalar os programas necessários",
     "Instala pelo sistema os programas que a recuperação usa. Pede a senha.", ("programas", "interface"), "dependencias"),
    ("upstream", "Baixar o projeto de base",
     "Baixa da internet o código aberto em que a recuperação se apoia, numa versão já revisada.", ("upstream",),
     "baixar-upstream"),
    ("firmware", "Obter o firmware", PORQUE_FIRMWARE, ("firmware",), "baixar-firmware"),
    ("iommufd", "Ativar o acesso direto ao SSD",
     "Liga um recurso do sistema (iommufd) que deixa o aplicativo falar direto com o SSD. Pede a senha.",
     ("iommufd",), "iommufd"),
    ("vfio", "Preparar o SSD",
     "Tira o SSD do uso normal do sistema para a recuperação. Ele some dos discos até ser devolvido. Pede a senha.",
     ("driver",), "preparar"),
)


INCLUIDO = "Incluído no aplicativo"


def passos_preparacao(itens, devs=(), falhas=(), instalado=None, fw_embutido=False):
    """[{"id","titulo","texto","estado","detalhe","acao","incluido"}] para a pagina Preparacao.
    estado: "feito", "pendente", "erro" (a ultima tentativa deste passo falhou: 'falhas') ou
    "desconhecido" (o diagnostico ainda nao disse nada) ou, so no passo do SSD, "aguardando" (nenhum
    SSD InnoGrit no barramento: nao ha o que preparar, e nenhum botao aparece). Instalado pelo pacote, o projeto de base
    ja vem junto; o firmware tambem, se a conferencia disse que ele e o embutido (fw_embutido)."""
    instalado = INSTALADO if instalado is None else instalado
    por_id = {i.get("id"): i for i in itens if isinstance(i, dict)}
    saida = []
    for pid, titulo, texto, ids, acao in PASSOS_PREPARACAO:
        vistos = [por_id[i] for i in ids if i in por_id]
        ruins = [i for i in vistos if i.get("estado") in ("aviso", "erro")]
        if pid == "vfio":
            prontos = [d for d in devs if situacao_dispositivo(d)["pronto"]]
            travados = [d for d in devs if isinstance(d, dict) and d.get("travado")]
            if not prontos and travados and len(travados) == len(devs):
                saida.append({"id": pid, "titulo": titulo, "texto": texto, "estado": "bloqueado", "acao": None,
                              "incluido": False,
                              "detalhe": "o SSD está com o firmware travado e não está em ROM mode: não há o que "
                                         "preparar. Veja o Diagnóstico."})
                continue
            estado = "feito" if prontos else "pendente" if devs else "aguardando"
            detalhe = ("O SSD está preparado." if prontos else
                       "nenhum SSD InnoGrit encontrado. O botão \"Preparar o SSD\" aparece na lista de SSDs "
                       "abaixo quando ele for detectado." if not devs else
                       "use o botão \"Preparar o SSD\" na lista de SSDs abaixo.")
        elif not vistos:
            estado, detalhe = "desconhecido", "Ainda não verificado."
        elif ruins:
            estado, detalhe = "pendente", " ".join(str(i.get("detalhe") or "") for i in ruins).strip()
        else:
            estado, detalhe = "feito", " ".join(str(i.get("detalhe") or "") for i in vistos).strip()
        if estado != "feito" and pid in falhas:
            estado = "erro"
        incluido = (pid == "upstream" and instalado) or (pid == "firmware" and bool(fw_embutido))
        if incluido:
            estado, detalhe = "feito", INCLUIDO + "."
        saida.append({"id": pid, "titulo": titulo, "texto": texto, "estado": estado, "detalhe": detalhe,
                      "acao": acao, "incluido": incluido})
    return saida


def proximo_passo(passos):
    """Primeiro passo que ainda nao esta feito, ou None."""
    return next((p for p in passos if p["estado"] != "feito"), None)


# ---------------------------------------------------------------- estado que sobrevive ao desligamento
def pasta_estado():
    base = os.environ.get("XDG_STATE_HOME") or os.path.join(os.path.expanduser("~"), ".local", "state")
    return os.path.join(base, "ig5236")


class Estado:
    """O que o aplicativo lembra entre uma abertura e outra (o corte de energia fica no meio do
    processo). Arquivo JSON com escrita atomica (temporario + rename). Arquivo ausente, ilegivel
    ou corrompido nunca impede de abrir: vale o estado inicial. Nada aqui libera a gravacao: a
    regra do check (RegraRun) vale so dentro de uma sessao."""

    PADRAO = {
        "versao": 1,
        "boas_vindas": False,      # a tela de boas-vindas ja foi vista
        "passos": [],              # ids dos passos da Preparacao ja concluidos
        "dispositivo": None,       # endereco PCI escolhido por ultimo
        "ultimo_check": None,      # {"dev", "quando", "estado"} do ultimo check bem-sucedido (so informa)
        "gravacao_fim": None,      # {"dev", "quando"}: a gravacao chegou ao "FIM. AGORA"
        "pos": {},                 # passos da Pos-recuperacao: {"cortou": bool, "relatorio": bool, ...}
        "jumper": None,            # {"dev", "quando"}: o SSD foi visto com o firmware travado (caso do jumper)
        "tutorial": [],            # itens do tutorial guiado ja marcados
    }

    def __init__(self, caminho=None):
        self.caminho = caminho or os.path.join(pasta_estado(), "estado.json")
        self.d = json.loads(json.dumps(self.PADRAO))
        self.problema = None       # por que o arquivo nao foi aproveitado (so para o registro)

    @classmethod
    def carregar(cls, caminho=None):
        e = cls(caminho)
        try:
            with open(e.caminho, "rb") as f:
                bruto = json.loads(f.read(1 << 20).decode("utf-8"))
        except FileNotFoundError:
            return e
        except (OSError, ValueError) as erro:
            e.problema = f"{type(erro).__name__}: {erro}"
            return e
        if not isinstance(bruto, dict):
            e.problema = "o arquivo não tem o formato esperado"
            return e
        tipos = {"boas_vindas": bool, "passos": list, "dispositivo": (str, type(None)),
                 "ultimo_check": (dict, type(None)), "gravacao_fim": (dict, type(None)), "pos": dict,
                 "jumper": (dict, type(None)), "tutorial": list}
        for chave, tipo in tipos.items():
            if chave in bruto and isinstance(bruto[chave], tipo):
                e.d[chave] = bruto[chave]
        e.d["passos"] = [p for p in e.d["passos"] if isinstance(p, str)]
        e.d["tutorial"] = [p for p in e.d["tutorial"] if isinstance(p, str)]
        if e.d["dispositivo"] is not None and not dev_valido(e.d["dispositivo"]):
            e.d["dispositivo"] = None
        return e

    def __getitem__(self, chave):
        return self.d[chave]

    def salvar(self, **mudancas):
        """Aplica as mudancas e grava. Devolve False se nao deu para gravar (o app segue igual)."""
        for chave, valor in mudancas.items():
            if chave not in self.PADRAO or chave == "versao":
                raise KeyError(chave)
            self.d[chave] = valor
        pasta = os.path.dirname(self.caminho)
        tmp = None
        try:
            os.makedirs(pasta, mode=0o700, exist_ok=True)
            fd, tmp = tempfile.mkstemp(prefix=".estado-", dir=pasta)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(self.d, f, ensure_ascii=False, indent=1)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.caminho)
            return True
        except (OSError, TypeError, ValueError):
            if tmp:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
            return False

    def marca_pos(self, chave, valor=True):
        return self.salvar(pos=dict(self.d["pos"], **{chave: valor}))

    def gravacao_terminou(self, dev):
        """A gravacao chegou ao fim: daqui em diante o app abre na Pos-recuperacao."""
        return self.salvar(gravacao_fim={"dev": dev, "quando": time.time()}, pos={})

    def recomecar(self):
        """Esquece a gravacao terminada (a pessoa vai recuperar de novo, ou terminou o pos)."""
        return self.salvar(gravacao_fim=None, pos={})

    def viu_travado(self, dev):
        """O SSD apareceu com o firmware travado: os avisos do jumper passam a valer para ele."""
        atual = self.d["jumper"]
        if isinstance(atual, dict) and atual.get("dev") == dev:
            return True
        return self.salvar(jumper={"dev": dev, "quando": time.time()})

    def esquece_jumper(self):
        return self.salvar(jumper=None) if self.d["jumper"] is not None else True


# ---------------------------------------------------------------- jumper do ROM mode

JUMPER_PASSOS = (
    "Desligue o computador e tire da tomada.",
    "Na placa do SSD, ligue os dois pontos de teste com um fio fino: segundo relatos, o ponto do ROM "
    "(GPIO11) ao 1V8. Os nomes variam entre placas: confira na sua. Nunca ligue o 1V8 ao GND.",
    "Encaixe o SSD, ligue o computador e clique em Verificar no Diagnóstico: ele deve aparecer em ROM mode "
    "(MN-5236, cerca de 2 GB).",
    "Recupere sem mexer no jumper com o computador ligado.",
    "No fim: desligue, tire da tomada e TIRE o jumper antes do corte de energia. Com o jumper ligado, o SSD "
    "volta em ROM mode.",
)

JUMPER_RISCO = ("Os pontos não têm documentação oficial, e um fio no lugar errado (por exemplo 1V8 com GND) pode "
                "queimar o SSD. Se não tiver certeza, peça ajuda a um técnico de eletrônica.")


def gatilho_jumper(devs, estado):
    """Quando orientar o jumper do ROM mode, a partir do ultimo diagnostico e do estado salvo.

    Devolve None ou {"id", "nivel" (info|aviso|erro), "titulo", "texto"}. Casos, em ordem:
      travado      um SSD esta com o firmware travado: o jumper e o caminho (depois do corte de energia)
      voltou_rom   depois da gravacao e do corte de energia, o SSD voltou em ROM mode: jumper esquecido?
      tirar        a gravacao terminou e ainda falta o corte de energia, num SSD que estava travado
      com_jumper   SSD em ROM mode que antes estava travado: o jumper esta ligado; deixe ate o fim
      sumiu        nenhum SSD InnoGrit (so informa: o jumper e o ultimo recurso)"""
    devs = [d for d in (devs or []) if isinstance(d, dict)]
    jumper = estado["jumper"] if isinstance(estado["jumper"], dict) else None
    fim = estado["gravacao_fim"] if isinstance(estado["gravacao_fim"], dict) else None
    cortou = bool(estado["pos"].get("cortou"))
    rom = [d for d in devs if d.get("rom_mode")]
    if any(d.get("travado") for d in devs):
        return {"id": "travado", "nivel": "erro", "titulo": "Firmware travado: o caminho é o jumper do ROM mode",
                "texto": "Primeiro corte a energia (desligue, tire da tomada por 30 segundos, ligue) e verifique de "
                         "novo. Se continuar travado, force o ROM mode com o jumper na placa do SSD."}
    if fim and cortou and rom:
        return {"id": "voltou_rom", "nivel": "erro", "titulo": "O SSD voltou em ROM mode depois da gravação",
                "texto": "O jumper ainda está ligado? Desligue, tire da tomada, TIRE o jumper, espere 30 segundos "
                         "e ligue de novo." + ("" if jumper else " Se não usou jumper, repita o corte de energia "
                                               "com calma (chave da fonte desligada por um minuto).")}
    if fim and not cortou and jumper:
        return {"id": "tirar", "nivel": "aviso", "titulo": "Antes do corte de energia: TIRE o jumper",
                "texto": "Desligue o computador, tire da tomada e tire o jumper do SSD. Só então espere 30 "
                         "segundos e ligue. Com o jumper ligado, o SSD volta em ROM mode."}
    if jumper and rom and not fim:
        return {"id": "com_jumper", "nivel": "info", "titulo": "ROM mode com o jumper: pode recuperar",
                "texto": "O SSD estava travado e agora está em ROM mode. Não mexa no jumper com o computador "
                         "ligado. Recupere; no fim, desligue e tire o jumper antes do corte de energia."}
    if not devs and not fim:
        return {"id": "sumiu", "nivel": "info", "titulo": "Se o SSD não aparece de jeito nenhum",
                "texto": "Confira o slot M.2 (adaptador USB não serve) e faça um corte de energia. Se mesmo assim "
                         "ele não aparecer, o jumper do ROM mode é o último recurso."}
    return None


# ---------------------------------------------------------------- tutorial guiado (pagina do app)
# Cada passo: id, titulo, texto, figura (ilustracao ou None), itens [(id, texto)] para marcar,
# ir (pagina do app, rotulo do botao) ou None, escolhas [(rotulo, id do passo)] e ramo (caso
# especial, fora da sequencia: o "Proximo" dele leva a 'segue').
TUTORIAL_PASSOS = (
    {"id": "antes", "titulo": "Antes de começar", "figura": "ssd-slot.svg",
     "texto": "Este tutorial é para SSDs com controlador InnoGrit IG5236 (por exemplo o Netac NV7000) que pararam de "
              "funcionar depois de uma atualização de firmware ou de um defeito: aparecem com uns 2 GB e o nome "
              "MN-5236, ou nem ficam prontos ao ligar. A recuperação APAGA tudo: os dados antigos não voltam. Se o "
              "SSD ainda está na garantia, use a garantia primeiro.",
     "itens": (("a1", "O SSD está num slot M.2 da placa-mãe (adaptador USB não serve)."),
               ("a2", "O computador está numa tomada confiável e não vai ser suspenso durante a gravação."),
               ("a3", "Aceito que o SSD pode não voltar e que os dados antigos dele não serão recuperados."))},
    {"id": "preparar_app", "titulo": "Programas e firmware", "figura": None,
     "texto": "Na página Preparação, o aplicativo instala o que falta (com a sua senha) e confere o pacote de firmware. "
              "Se o firmware já vem no aplicativo, esse passo aparece como incluído.",
     "itens": (("i1", "Os programas necessários estão instalados."),
               ("i2", "O firmware aparece como conferido.")),
     "ir": ("preparacao", "Abrir a Preparação")},
    {"id": "diagnostico", "titulo": "Como o SSD aparece?", "figura": "rom-mode.svg",
     "texto": "Com o computador desligado, encaixe o SSD, ligue e abra o Diagnóstico. Depois escolha abaixo o caso que "
              "o Diagnóstico mostrou. O caso que o aplicativo detectou agora fica destacado.",
     "ir": ("diagnostico", "Abrir o Diagnóstico"),
     "escolhas": (("Em ROM mode (MN-5236, 2 GB)", "preparar"), ("Firmware travado", "travado"),
                  ("Não aparece", "sumiu"), ("Já funciona (capacidade inteira)", "saudavel"))},
    {"id": "travado", "titulo": "Firmware travado", "figura": "corte-energia.svg", "ramo": True, "segue": "jumper",
     "texto": "O firmware gravado no SSD começa a rodar e trava antes de ficar pronto: o Linux espera uns 80 segundos "
              "no boot e desiste. Nesse estado nenhum programa conversa com ele. Primeiro tente o corte de energia; "
              "se continuar travado, o caminho é o jumper do ROM mode.",
     "itens": (("t1", "Desliguei, tirei da tomada, esperei 30 segundos e liguei de novo."),
               ("t2", "Verifiquei de novo no Diagnóstico e continua travado.")),
     "ir": ("diagnostico", "Verificar de novo")},
    {"id": "sumiu", "titulo": "O SSD não aparece", "figura": "ssd-slot.svg", "ramo": True, "segue": "jumper",
     "texto": "Nenhum dispositivo InnoGrit foi encontrado. Confira o encaixe e o slot antes de qualquer outra coisa. "
              "Se mesmo assim ele não aparecer, o jumper do ROM mode é o último recurso; se nem com ele aparecer, o "
              "defeito provavelmente é de hardware.",
     "itens": (("s1", "O SSD está bem encaixado e parafusado no slot M.2 da placa-mãe."),
               ("s2", "O slot está ativo no BIOS/UEFI e testei outro slot, se houver."),
               ("s3", "Fiz um corte de energia de 30 segundos e verifiquei de novo.")),
     "ir": ("diagnostico", "Verificar de novo")},
    {"id": "saudavel", "titulo": "Não há o que recuperar", "figura": None, "ramo": True, "segue": None,
     "texto": "Se o SSD aparece com o nome da marca e a capacidade inteira, ele não está em ROM mode: não use este "
              "aplicativo nele. A verificação recusa SSDs saudáveis e nada é gravado. Se o problema é outro "
              "(lentidão, erros), faça backup e consulte a garantia."},
    {"id": "jumper", "titulo": "O jumper do ROM mode", "figura": "jumper.svg", "ramo": True, "segue": "preparar",
     "texto": "O controlador tem um modo de recuperação gravado no próprio chip. Com dois pontos de teste da placa "
              "ligados entre si na hora de ligar, ele ignora o firmware quebrado e sobe em ROM mode. " + JUMPER_RISCO,
     "itens": tuple((f"j{n}", p) for n, p in enumerate(JUMPER_PASSOS, 1)),
     "ir": ("diagnostico", "Verificar no Diagnóstico")},
    {"id": "preparar", "titulo": "Preparar o SSD", "figura": None,
     "texto": "Na Preparação, ative o acesso direto ao SSD (iommufd) e clique em Preparar o SSD: ele sai do uso normal "
              "e fica reservado para a recuperação. Não o deixe parado muito tempo depois disso.",
     "itens": (("p1", "O acesso direto ao SSD está ativado."), ("p2", "Cliquei em Preparar o SSD.")),
     "ir": ("preparacao", "Abrir a Preparação")},
    {"id": "verificar", "titulo": "Verificar (só leitura)", "figura": None,
     "texto": "Na Recuperação, escolha o SSD e clique em Verificar. A verificação só lê: liga o controlador e pergunta "
              "quem ele é. Se disser “em ROM mode” ou “parado no programmer”, pode recuperar. Se disser “firmware "
              "travado”, volte ao passo do jumper. Se disser que não está em ROM mode, não grave nada.",
     "itens": (("v1", "A verificação disse que pode recuperar."),),
     "ir": ("recuperacao", "Abrir a Recuperação")},
    {"id": "gravar", "titulo": "Gravar", "figura": "etapas.svg",
     "texto": "Clique em Recuperar, leia os avisos e confirme. São uns 4 minutos e duas confirmações digitadas: a "
              "primeira grava o loader e o programmer (ainda não apaga nada); então o SSD informa o tipo de memória "
              "(NAND) e o aplicativo PARA se ela não combinar com o pacote; a segunda apaga e grava o firmware "
              "definitivo. Opcional: ligue “Gravar o modelo e o número de série” para o SSD voltar com o nome da marca.",
     "itens": (("g1", "Fiquei perto do computador, sem suspender nem desligar."),
               ("g2", "O aplicativo mostrou “Gravação concluída”.")),
     "ir": ("recuperacao", "Abrir a Recuperação")},
    {"id": "corte", "titulo": "Corte de energia", "figura": "corte-energia.svg",
     "texto": "O firmware novo só vale depois de o computador ficar sem energia. Reiniciar não basta. Se você usou o "
              "jumper, tire-o agora, com o computador fora da tomada: com ele ligado, o SSD volta em ROM mode.",
     "itens": (("c1", "Cliquei em Concluir e desliguei o computador."),
               ("c2", "Se usei o jumper: tirei o jumper."),
               ("c3", "Deixei 30 segundos sem energia e liguei de novo.")),
     "ir": ("pos", "Abrir a Pós-recuperação")},
    {"id": "pos", "titulo": "Conferir e testar", "figura": None,
     "texto": "Na Pós-recuperação: gere o relatório (deve dizer que o SSD voltou com a capacidade inteira), leia a saúde "
              "(SMART), rode o teste rápido e, antes de confiar dados ao SSD, o teste completo. Se quiser, grave o "
              "nome do modelo e desligue a economia de energia profunda (APST). Mesmo aprovado, mantenha cópia do que "
              "for importante.",
     "itens": (("q1", "O relatório diz que o SSD voltou."), ("q2", "Saúde (SMART) lida."),
               ("q3", "Teste rápido aprovado (Data LOST: 0)."), ("q4", "Teste completo aprovado."),
               ("q5", "Nome gravado (opcional) e APST desligado.")),
     "ir": ("pos", "Abrir a Pós-recuperação")},
)
TUTORIAL_SEQUENCIA = tuple(p["id"] for p in TUTORIAL_PASSOS if not p.get("ramo"))


def passo_tutorial(id_):
    return next((p for p in TUTORIAL_PASSOS if p["id"] == id_), None)


def tutorial_vizinhos(id_):
    """(anterior, proximo) de um passo. Um caso especial volta ao Diagnostico e segue para 'segue'."""
    p = passo_tutorial(id_)
    if p is None:
        return None, TUTORIAL_SEQUENCIA[0]
    if p.get("ramo"):
        return "diagnostico", p.get("segue")
    i = TUTORIAL_SEQUENCIA.index(id_)
    return (TUTORIAL_SEQUENCIA[i - 1] if i else None,
            TUTORIAL_SEQUENCIA[i + 1] if i + 1 < len(TUTORIAL_SEQUENCIA) else None)


def tutorial_caso(devs):
    """Caso que o ultimo diagnostico mostra, para destacar no passo 'Como o SSD aparece?'."""
    devs = [d for d in (devs or []) if isinstance(d, dict)]
    if not devs:
        return "sumiu"
    if any(d.get("travado") for d in devs):
        return "travado"
    if any(d.get("rom_mode") for d in devs):
        return "rom"
    return "saudavel"


def tutorial_progresso(marcados):
    todos = [i for p in TUTORIAL_PASSOS if not p.get("ramo") for i, _ in p.get("itens", ())]
    feitos = sum(1 for i in todos if i in set(marcados or ()))
    return feitos, len(todos)


def jumper_resolvido(devs, estado):
    """Depois do corte de energia, o SSD apareceu fora do ROM mode e sem travar: o jumper ja foi tirado."""
    devs = [d for d in (devs or []) if isinstance(d, dict)]
    return (isinstance(estado["jumper"], dict) and bool(estado["pos"].get("cortou")) and bool(devs)
            and not any(d.get("rom_mode") or d.get("travado") for d in devs))


def pagina_inicial(estado):
    """Pagina em que o aplicativo abre (sem executor rodando; com um, a conexao leva ao
    acompanhamento): boas-vindas no primeiro uso, Pos-recuperacao depois de uma gravacao que
    terminou, senao a Preparacao."""
    if not estado["boas_vindas"]:
        return "inicio"
    if estado["gravacao_fim"] and not estado["pos"].get("concluido"):
        return "pos"
    return "preparacao"


# Passos da Pos-recuperacao: (chave no estado, titulo)
PASSOS_POS = (
    ("cortou", "Cortar a energia"),
    ("relatorio", "Conferir se o SSD voltou"),
    ("smart", "Ler a saúde do disco"),
    ("f3", "Testar o disco inteiro"),
)


def proximo_pos(estado):
    """Frase que explica o proximo passo da Pos-recuperacao."""
    pos = estado["pos"]
    if not pos.get("cortou"):
        return ("A gravação terminou. Agora o computador precisa ficar SEM energia: desligue, desligue a chave da "
                "fonte (ou tire da tomada), espere 30 segundos e ligue de novo. Reiniciar não basta.")
    if not pos.get("relatorio"):
        return "Próximo passo: gerar o relatório para conferir se o SSD voltou com a capacidade real."
    if not pos.get("smart"):
        return "O SSD voltou. Próximo passo: ler a saúde do disco."
    if not pos.get("f3"):
        return "Próximo passo: testar o disco inteiro antes de guardar dados importantes nele."
    return "Tudo conferido. Mantenha backup do que for importante."


def nome_digitado(modelo, serie):
    """(modelo, serie) do que a pessoa digitou (sem espacos nas pontas), ou None se nao vale."""
    if not isinstance(modelo, str) or not isinstance(serie, str):
        return None
    nome = (modelo.strip(), serie.strip())
    return nome if oem.nome_valido(*nome) else None


def erro_do_nome(modelo, serie):
    """Frase curta dizendo o que falta no nome digitado ("" se esta bom)."""
    m, s = (modelo or "").strip(), (serie or "").strip()
    if not m or not s:
        return "Preencha o modelo e o número de série."
    if len(m) > oem.MODELO_LEN:
        return f"O modelo tem {len(m)} caracteres; o máximo é {oem.MODELO_LEN}."
    if len(s) > oem.SN_LEN:
        return f"O número de série tem {len(s)} caracteres; o máximo é {oem.SN_LEN}."
    if nome_digitado(m, s) is None:
        return "Use só letras sem acento, números, espaços e símbolos comuns."
    return ""


def situacao_nome(disco, pos):
    """O que a linha "Nome do SSD" mostra e permite: {"texto", "pode", "pode_voltar"}."""
    if not disco:
        return {"texto": "Disponível quando o SSD recuperado aparecer no Diagnóstico.", "pode": False,
                "pode_voltar": False}
    agora = f"Agora: {disco.get('modelo') or '?'} (série {disco.get('serial') or '?'})."
    voltar = bool(pos.get("nome"))
    if disco.get("firmware") and disco.get("firmware") != "3.S.J.11":
        return {"texto": agora + " Só funciona no firmware 3.S.J.11.", "pode": False, "pode_voltar": False}
    if pos.get("nome") and pos.get("nome_gravado"):
        g = pos["nome_gravado"]
        agora = (f"Nome gravado: {g[0]} (série {g[1]}). O sistema mostra o nome novo depois de desligar e ligar "
                 "o computador.")
    elif disco.get("modelo") == "INNOGRIT":
        agora += " É o nome genérico do firmware: escolha o modelo do seu SSD."
    return {"texto": agora, "pode": not disco.get("montado"), "pode_voltar": voltar}


# ---------------------------------------------------------------- atalho no menu de aplicativos
APP_ID = "io.github.opoeta.RecuperacaoIG5236"
ICONE = os.path.join(TOOLS, "ilustracoes", "icone.svg")


def caminho_atalho():
    base = os.environ.get("XDG_DATA_HOME") or os.path.join(os.path.expanduser("~"), ".local", "share")
    return os.path.join(base, "applications", "ig5236-recuperacao.desktop")


def _aspas_exec(texto):
    """Argumento do Exec de um .desktop, entre aspas (a especificacao pede escapar " ` $ e \\)."""
    for c in ("\\", '"', "`", "$"):
        texto = texto.replace(c, "\\" + c)
    return '"' + texto.replace("%", "%%") + '"'


def texto_atalho(raiz=ROOT, python=PYTHON_ROOT):
    """Conteudo do .desktop: abre o aplicativo direto (python3 -B -I tools/janela.py, caminho absoluto)."""
    janela = os.path.join(raiz, "tools", "janela.py")
    if any(c in raiz for c in "\n\r"):
        raise ValueError("o caminho do aplicativo tem quebra de linha")
    return "\n".join([
        "[Desktop Entry]",
        "Type=Application",
        "Version=1.0",
        "Name=Recuperação de SSD IG5236",
        "Comment=Recupera SSDs InnoGrit IG5236 travados em ROM mode (MN-5236, 2 GB)",
        f"Exec={python} -B -I {_aspas_exec(janela)}",
        f"Path={raiz}",
        f"Icon={os.path.join(raiz, 'tools', 'ilustracoes', 'icone.svg')}",
        "Terminal=false",
        "Categories=System;Utility;",
        f"StartupWMClass={APP_ID}",
        "StartupNotify=true",
        "",
    ])


def atalho_dispensado(destino=None, instalado=None):
    """Nao ha por que oferecer o atalho: o pacote instalado ja traz o dele, ou ele ja foi criado."""
    return bool(INSTALADO if instalado is None else instalado) or atalho_existe(destino)


def atalho_existe(destino=None):
    return os.path.isfile(destino or caminho_atalho())


def criar_atalho(destino=None, raiz=ROOT):
    """Grava o .desktop (escrita atomica). Devolve o caminho; levanta OSError se nao der."""
    destino = destino or caminho_atalho()
    pasta = os.path.dirname(destino)
    os.makedirs(pasta, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".ig5236-", suffix=".desktop", dir=pasta)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(texto_atalho(raiz))
        os.chmod(tmp, 0o644)
        os.replace(tmp, destino)
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return destino


# ---------------------------------------------------------------- teste F3 e discos
RE_DISCO = re.compile(r"nvme\d+n\d+")


def disco_do_dispositivo(d):
    """Nome do disco (ex.: "nvme1n1") de um dict de diagnostico.dispositivos(), ou None."""
    for b in (d.get("blocos") or []) if isinstance(d, dict) else []:
        if isinstance(b, dict) and isinstance(b.get("nome"), str) and RE_DISCO.fullmatch(b["nome"]):
            return b["nome"]
    return None


def discos_recuperados(devs):
    """SSDs que ja voltaram ao uso normal (driver nvme, fora do ROM mode):
    [{"dev", "disco", "tamanho_bytes", "titulo", "montado"}]. So neles cabem o SMART e o F3."""
    saida = []
    for d in devs:
        if not isinstance(d, dict) or not dev_valido(d.get("endereco")) or d.get("driver") != "nvme":
            continue
        if d.get("rom_mode") or d.get("id") == ID_ROM:
            continue
        disco = disco_do_dispositivo(d)
        tam = next((b.get("tamanho_bytes") for b in d.get("blocos") or [] if b.get("nome") == disco), None)
        saida.append({"dev": d["endereco"], "disco": disco, "tamanho_bytes": tam,
                      "titulo": descreve_dispositivo(d)[0], "montado": bool(d.get("montado")),
                      "modelo": d.get("modelo"), "serial": d.get("serial"), "firmware": d.get("firmware_rev")})
    return saida


def nome_confere(texto, disco):
    """A pessoa digitou exatamente o nome do disco que sera apagado?"""
    return bool(disco) and isinstance(texto, str) and texto.strip() == disco


def capacidade_legivel(n):
    if not isinstance(n, (int, float)) or n <= 0:
        return "tamanho desconhecido"
    return f"{n / 1e12:.2f} TB".replace(".", ",") if n >= 1e12 else f"{n / 1e9:.1f} GB".replace(".", ",")


RE_F3 = re.compile(r"^\s*(Data LOST|Corrupted|Slightly changed|Overwritten):\s*(.+)$")


RE_RESULTADO_F3 = re.compile(r"^\s*RESULTADO (APROVADO|REPROVADO)\b")
RE_FIM_VELOCIDADE = re.compile(r"^\s*RESULTADO VELOCIDADE\b")
RE_PROGRESSO = re.compile(r"^\s*PROGRESSO (\d{1,3})%\s*$")


def classifica_f3(texto):
    """Marca de uma linha do registro do teste: "ok" para aprovado/perda zero, "erro" para
    reprovado/qualquer perda, "etapa" para as linhas ETAPA."""
    m = RE_RESULTADO_F3.match(texto)
    if m:
        return "ok" if m.group(1) == "APROVADO" else "erro"
    m = RE_F3.match(texto)
    if m:
        return "ok" if m.group(2).strip().startswith("0.00 Byte") else "erro"
    if texto.lstrip().startswith("ETAPA "):
        return "etapa"
    if RE_VELOCIDADE.match(texto) or RE_FIM_VELOCIDADE.match(texto):
        return "ok"
    return classifica(texto)


def resultado_f3(linhas):
    """None enquanto o teste nao disse o resultado; True se aprovado (nada se perdeu); False se
    reprovado. Vale a linha "RESULTADO APROVADO|REPROVADO"; sem ela, o ULTIMO resumo do f3read
    (Data LOST e as linhas de corrompido/alterado/sobrescrito todas em zero)."""
    resultado = final = None
    for texto in linhas:
        m = RE_RESULTADO_F3.match(texto)
        if m:
            final = m.group(1) == "APROVADO"
            continue
        m = RE_F3.match(texto)
        if not m:
            continue
        zero = m.group(2).strip().startswith("0.00 Byte")
        if m.group(1) == "Data LOST":
            resultado = zero
        elif resultado is not None and not zero:
            resultado = False
    if final is not None:
        return final and resultado is not False
    return resultado


RE_VELOCIDADE = re.compile(r"^\s*VELOCIDADE (\w+) ([\d.]+) MB/s (\d+) IOPS \| (.+)$")

# Referencia de fabrica (sequencial, MB/s), para comparar: Netac NV7000 2 TB (ficha tecnica)
REFERENCIA_VELOCIDADE = {"seq_leitura": 7200, "seq_escrita": 6800}


def velocidades(linhas):
    """[(chave, rotulo, MB/s, IOPS)] medidos no fim do teste (a ultima medicao de cada chave vale)."""
    achados = {}
    for texto in linhas:
        m = RE_VELOCIDADE.match(texto)
        if m:
            achados[m.group(1)] = (m.group(1), m.group(4).strip(), float(m.group(2)), int(m.group(3)))
    return list(achados.values())


def texto_velocidades(medidas):
    """Resumo de uma linha por medicao, com a referencia de fabrica quando houver."""
    linhas = []
    for chave, rotulo, mbs, iops in medidas:
        t = f"{rotulo}: {mbs:,.0f} MB/s".replace(",", ".")
        if chave.startswith("rnd"):
            t += f" ({iops:,} IOPS)".replace(",", ".")
        ref = REFERENCIA_VELOCIDADE.get(chave)
        if ref:
            t += f" — {100 * mbs / ref:.0f}% dos {ref:,} MB/s da ficha".replace(",", ".")
        linhas.append(t)
    return "\n".join(linhas)


RE_LIVRE = re.compile(r"^\s*Free space:\s*([\d.]+)\s*(Byte|KB|MB|GB|TB)s?\b")
RE_ARQ_F3 = re.compile(r"^\s*(Creating|Validating) file (\d+)\.h2w")
_UNIDADES = {"Byte": 1, "KB": 1 << 10, "MB": 1 << 20, "GB": 1 << 30, "TB": 1 << 40}
# Fases do teste final, na ordem, com o peso de cada uma na barra de andamento
FASES_F3 = (("preparar", "Preparar", 0.04), ("gravar", "Gravar", 0.43), ("ler", "Ler e conferir", 0.43),
            ("velocidade", "Medir a velocidade", 0.10))


def progresso_f3(linhas):
    """{"fase", "fracao" (0 a 1, do teste inteiro), "texto"} lido do registro do teste final."""
    modo, total, livre, fase = None, None, None, None
    criados = conferidos = medidos = 0
    for t in linhas:
        if t.startswith("MODO "):
            modo = t.split()[1]
        elif t.lstrip().startswith("ETAPA "):
            e = t.strip()[6:]
            fase = ("preparar" if e.startswith(("apagando", "formatando")) else "gravar" if e.startswith("escrevendo")
                    else "ler" if e.startswith("lendo") else "velocidade" if e.startswith("medindo") else fase)
        elif RE_RESULTADO_F3.match(t) or RE_FIM_VELOCIDADE.match(t):
            fase = "fim"
        m = RE_LIVRE.match(t)
        if m and livre is None:
            livre = float(m.group(1)) * _UNIDADES[m.group(2)]
        m = RE_ARQ_F3.match(t)
        if m:
            n = int(m.group(2))
            if m.group(1) == "Creating":
                criados = max(criados, n)
            else:
                conferidos = max(conferidos, n)
        if RE_VELOCIDADE.match(t) or (t.startswith("VELOCIDADE ") and " falhou" in t):
            medidos += 1
    if livre:
        total = max(1, int(-(-livre // (1 << 30))))
        if modo == "rapido":
            total = min(total, 100)
    total = max(total or 0, criados, conferidos) or None
    fases = fases_f3(modo)
    pesos = {f: w for f, _, w in fases}
    antes = lambda f: sum(w for g, _, w in fases[:[x for x, _, _ in fases].index(f)])
    if fase is None:
        return {"fase": None, "fracao": 0.0, "texto": "", "modo": modo}
    if fase == "fim":
        return {"fase": "fim", "fracao": 1.0, "modo": modo,
                "texto": "Medição concluída" if modo == "velocidade" else "Teste concluído"}
    if fase not in pesos:
        fase = fases[0][0]
    if fase == "preparar":
        dentro, texto = 0.5, "Preparando o disco para o teste"
    elif fase == "gravar":
        dentro = criados / total if total else 0
        texto = f"Gravando dados de teste: {criados} de {total} GB" if total else "Gravando dados de teste"
    elif fase == "ler":
        dentro = conferidos / total if total else 0
        texto = f"Lendo e conferindo: {conferidos} de {total} GB" if total else "Lendo e conferindo"
    else:
        dentro = min(medidos / len(VELOCIDADE_CHAVES), 1)
        texto = f"Medindo a velocidade: {min(medidos, len(VELOCIDADE_CHAVES))} de {len(VELOCIDADE_CHAVES)} testes"
    return {"fase": fase, "fracao": min(1.0, antes(fase) + pesos[fase] * min(dentro, 1)), "texto": texto,
            "modo": modo}


def fases_f3(modo):
    """As fases mostradas para o modo: so preparar e medir quando e so a velocidade."""
    if modo == "velocidade":
        return (("preparar", "Preparar", 0.1), ("velocidade", "Medir a velocidade", 0.9))
    return FASES_F3


VELOCIDADE_CHAVES = ("seq_escrita", "seq_leitura", "rnd32_escrita", "rnd32_leitura", "rnd1_escrita", "rnd1_leitura")
# Linhas do grafico: (rotulo, chave da leitura, chave da escrita)
GRAFICO_VELOCIDADE = (("Sequencial 1 MiB · fila 8", "seq_leitura", "seq_escrita"),
                      ("Aleatório 4 KiB · fila 32", "rnd32_leitura", "rnd32_escrita"),
                      ("Aleatório 4 KiB · fila 1", "rnd1_leitura", "rnd1_escrita"))


def etapa_f3(linhas):
    """Texto da ultima linha "ETAPA ..." do teste (o que ele esta fazendo agora), ou ""."""
    for texto in reversed(linhas):
        if texto.lstrip().startswith("ETAPA "):
            return texto.strip()[6:].strip()
    return ""


def progresso_da_linha(texto):
    """Fracao (0 a 1) de uma linha "PROGRESSO NN%" de uma acao, ou None."""
    m = RE_PROGRESSO.match(texto or "")
    return min(int(m.group(1)), 100) / 100 if m else None


class Cauda:
    """Acompanha um arquivo de registro que cresce: ler() devolve as linhas completas novas.
    Arquivo trocado ou encolhido recomeca do zero. Nunca levanta."""

    def __init__(self, caminho, limite=1 << 20):
        self.caminho, self.limite = caminho, limite
        self.pos, self.resto, self.inode = 0, b"", None

    def ler(self):
        try:
            with open(self.caminho, "rb") as f:
                st = os.fstat(f.fileno())
                if self.inode != st.st_ino or st.st_size < self.pos:
                    self.pos, self.resto, self.inode = 0, b"", st.st_ino
                f.seek(self.pos)
                dados = f.read(self.limite)
                self.pos += len(dados)
        except OSError:
            return []
        *linhas, self.resto = (self.resto + dados).split(b"\n")
        return [l.decode("utf-8", "replace").rstrip("\r") for l in linhas]


def ler_log_em_partes(caminho, tamanho=1500):
    """Como ler_log(), mas devolve uma lista de pedacos, para inserir na tela aos poucos."""
    linhas = ler_log(caminho)
    return [linhas[i:i + tamanho] for i in range(0, len(linhas), tamanho)] or [[]]


# ---------------------------------------------------------------- ambiente
AGENTES_POLKIT = ("polkit-gnome-au", "polkit-kde-auth", "polkit-mate-aut", "lxqt-policykit", "lxpolkit",
                  "xfce-polkit", "gnome-shell", "cosmic-osd", "hyprpolkitagent", "polkit-ukui-aut",
                  "budgie-polkit", "cinnamon", "pantheon-agent-", "polkit-agent-he", "mate-polkit", "dms")


def agente_polkit(proc="/proc"):
    """Ha um agente grafico de senha (polkit) rodando para este usuario? True, False ou None se
    nao deu para saber. Sem agente, o pedido de senha nao aparece numa janela."""
    try:
        pids = [p for p in os.listdir(proc) if p.isdigit()]
    except OSError:
        return None
    uid, achou_algum = os.getuid(), False
    for pid in pids:
        try:
            if os.stat(os.path.join(proc, pid)).st_uid != uid:
                continue
            with open(os.path.join(proc, pid, "comm")) as f:
                nome = f.read().strip()
        except OSError:
            continue
        achou_algum = True
        if any(nome.startswith(a[:15]) for a in AGENTES_POLKIT):
            return True
    return False if achou_algum else None


def texto_senha(agente, instalado=None):
    """Como avisar que uma acao pede a senha, sem prometer o que nao sabemos. Instalado, a senha
    vale por alguns minutos (politica polkit auth_admin_keep)."""
    if agente:
        texto = "o sistema vai pedir a sua senha numa janela própria"
    else:
        texto = ("o sistema vai pedir a sua senha; se nenhuma janela de senha aparecer, este sistema não tem o "
                 "pedido de senha gráfico e a ação não será feita")
    if INSTALADO if instalado is None else instalado:
        texto += " (depois de digitada, ela vale por até 5 minutos sem pedir de novo)"
    return texto


def texto_do_que_vem(instalado=None):
    """Aviso, antes de verificar e gravar, de quantas senhas e confirmacoes virao."""
    senha = ("o sistema pede a sua senha, que depois vale por até 5 minutos sem pedir de novo,"
             if (INSTALADO if instalado is None else instalado) else
             "o sistema pede a sua senha duas vezes (uma para verificar, outra para gravar)")
    return (f"O que vem pela frente: {senha} e você confirma três vezes digitando uma frase (uma antes de "
            "começar e duas durante a gravação). A gravação leva uns 10 minutos.")


TEXTO_INSTALAR = ("O aplicativo passa a morar numa pasta do sistema que só o administrador altera (mais seguro) e "
                  "aparece no menu de aplicativos. O pacote gerado com o firmware é só para este computador: "
                  "não o distribua.")


GTK_MIN, ADW_MIN = (4, 12), (1, 5)


def versoes_ok(gtk, adw):
    """(ok, mensagem) para as versoes (maior, menor) do GTK e da libadwaita."""
    if tuple(gtk) >= GTK_MIN and tuple(adw) >= ADW_MIN:
        return True, ""
    return False, (f"Este aplicativo precisa do GTK {GTK_MIN[0]}.{GTK_MIN[1]} e da libadwaita {ADW_MIN[0]}.{ADW_MIN[1]} "
                   f"ou mais novos. Este sistema tem GTK {gtk[0]}.{gtk[1]} e libadwaita {adw[0]}.{adw[1]}. "
                   "Use um sistema mais novo (por exemplo, Ubuntu 24.04 ou mais recente).")


COR_NEUTRA = "#8a8a8a"                    # nos SVGs: tracos e textos neutros
COR_TEMA = {False: "#2e2e2e", True: "#e6e6e6"}  # o que entra no lugar: contraste > 4,5:1 nos dois temas


def svg_para_tema(nome, escuro):
    """Bytes do SVG de tools/ilustracoes com a cor neutra trocada pela do tema (claro/escuro)."""
    with open(os.path.join(ILUSTRACOES, nome), "rb") as f:
        return f.read().replace(COR_NEUTRA.encode(), COR_TEMA[bool(escuro)].encode())


# ---------------------------------------------------------------- encerrar uma simulacao
def encerrar_simulacao(pasta, proc=None, prazo=20.0):
    """Leva um executor SIMULADO ate o fim e o libera: responde ABORTAR aos pedidos de frase,
    encerra o hold e manda "tchau". So age se o "ola" disser que e simulacao: num executor real
    nao envia nada. Se o prazo estourar e 'proc' for o processo que esta janela lancou, mata-o
    (e so uma simulacao). Devolve "encerrada", "real" (nao tocou), "sumiu" ou "prazo"."""
    limite = time.monotonic() + prazo
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        s.settimeout(max(0.1, prazo))
        s.connect(caminho_socket(pasta))
        s.sendall((json.dumps({"tipo": "ola", "versao": VERSAO, "desde": 0}) + "\n").encode())
        f = s.makefile("rb")
        simulacao, aberto = False, {}
        while True:
            s.settimeout(max(0.05, limite - time.monotonic()))
            linha = f.readline(MAX_LINHA)
            if not linha:
                return "encerrada" if simulacao else "sumiu"
            try:
                m = json.loads(linha)
            except ValueError:
                continue
            if not isinstance(m, dict):
                continue
            tipo = m.get("tipo")
            if tipo == "ola":
                if not m.get("simulacao"):
                    return "real"
                simulacao = True
                continue
            if not simulacao:
                return "real"
            if tipo == "pedido":
                aberto[m.get("id")] = m.get("modo")
            elif tipo == "pedido_fechado":
                aberto.pop(m.get("id"), None)
            elif tipo == "fim":
                s.sendall(b'{"tipo": "tchau"}\n')
                return "encerrada"
            if m.get("seq") is None or tipo not in ("pedido", "pedido_fechado", "resposta", "log", "etapa"):
                continue
            # so responde quando ja leu tudo que havia (o pedido aberto e mesmo o ultimo)
            if select.select([s], [], [], 0.05)[0]:
                continue
            for pid, modo in list(aberto.items()):
                texto = "" if modo == "hold" else ABORTAR
                s.sendall((json.dumps({"tipo": "resposta", "id": pid, "texto": texto}) + "\n").encode())
                aberto.pop(pid, None)
    except (OSError, ValueError):
        if time.monotonic() >= limite - 0.05:
            if proc is not None and proc.poll() is None:
                try:
                    proc.kill()
                except OSError:
                    pass
            return "prazo"
        return "sumiu"
    finally:
        s.close()

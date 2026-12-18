#!/usr/bin/env python3
"""Aplicativo grafico da recuperacao do SSD InnoGrit IG5236 (GTK 4 + libadwaita).

Uso (SEM root):  python3 tools/janela.py
  --pasta DIR      pasta do socket do executor (padrao: /run/ig5236 e /run/user/UID/ig5236)
  --fechar-em S    fecha sozinha depois de S segundos (teste de fumaca)

A janela NAO segura o SSD: quem segura e o executor (tools/executor.py), e a janela so conversa
com ele pelo socket. Por isso:
  - fechar a janela, ou ela cair, nao muda nada no fluxo real; abrindo de novo ela reconecta e
    mostra o que perdeu (uma SIMULACAO, ao contrario, e encerrada ao fechar);
  - nao existe botao de parar ou matar o executor real. So o pedido "hold" tem a resposta que o
    proprio executor pede;
  - o que precisa de root passa pelo tools/acoes_root.py via pkexec, e o resto das tarefas pelo
    tools/acoes_usuario.py: a janela nunca roda como root e nunca usa shell;
  - a gravacao real so e oferecida depois de um check bem-sucedido do mesmo SSD nesta sessao
    (janela_modelo.RegraRun) e de uma tela de avisos com ESTOU PRONTO.
Quem usa nunca ve nome de programa auxiliar: cada passo e um botao, com progresso e resultado na
propria janela. O estado (passos feitos, gravacao terminada) fica em ~/.local/state/ig5236 e leva
a pessoa ao passo certo ao abrir de novo depois do corte de energia.
Toda a logica esta em tools/janela_modelo.py, sem GTK. Aqui, tudo que mexe em widget roda na
thread da interface (GLib.idle_add), e todo callback passa por Janela._seguro: um erro vira um
aviso na tela, nunca uma janela quebrada."""
import argparse, os, queue, sys, threading, time, traceback

import gi
gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Graphene", "1.0")
from gi.repository import Adw, Gdk, Gio, GLib, Graphene, Gtk, Pango

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import janela_modelo as J
import caminhos
import nomes_conhecidos
import oem

APP_ID = J.APP_ID
CSS = """
.faixa-simulacao { background-color: @warning_bg_color; color: @warning_fg_color;
                   font-weight: bold; padding: 8px 12px; }
.painel-pedido { padding: 14px; }
.painel-hold { border: 2px solid @error_color; }
.painel-hold.fim-ok { border-color: @success_color; }
.painel-destrutivo { border: 2px solid @warning_color; }
.frase { font-family: monospace; font-weight: bold; font-size: 1.15em; }
.etapa-atual { font-weight: bold; }
.painel-acao { padding: 10px 14px; border-top: 1px solid @borders; }
"""
# cor de cada marca do registro: (tema claro, tema escuro)
CORES = {
    "erro": ("#c01c28", "#ff7b63"),
    "atencao": ("#9c6a00", "#f8e45c"),
    "hold": ("#a51d2d", "#ffa348"),
    "pedido": ("#1a5fb4", "#99c1f1"),
    "etapa": ("#26a269", "#8ff0a4"),
    "ok": ("#26a269", "#8ff0a4"),
}
ICONES_ESTADO = {
    "ok": ("object-select-symbolic", "success"),
    "aviso": ("dialog-warning-symbolic", "warning"),
    "erro": ("dialog-error-symbolic", "error"),
    "info": ("dialog-information-symbolic", "dim-label"),
}
ROTULO_ESTADO = {"ok": "Certo", "aviso": "Aviso", "erro": "Problema", "info": "Informação"}
ICONES_PASSO = {
    "feito": ("object-select-symbolic", "success", "Feito"),
    "pendente": ("radio-symbolic", "accent", "A fazer"),  # circulo vazio: nao parece um botao
    "aguardando": ("drive-harddisk-solidstate-symbolic", "dim-label", "Esperando o SSD"),
    "bloqueado": ("dialog-warning-symbolic", "warning", "Não dá para continuar"),
    "erro": ("dialog-error-symbolic", "error", "Não deu certo"),
    "desconhecido": ("content-loading-symbolic", "dim-label", "Verificando"),
}
ICONES_ETAPA = {
    "pendente": ("radio-symbolic", "dim-label", ""),
    "atual": ("media-playback-start-symbolic", "accent", ""),
    "feita": ("object-select-symbolic", "success", ""),
    "pulada": ("media-skip-forward-symbolic", "dim-label", " (pulada)"),
    "problema": ("dialog-warning-symbolic", "error", " (parou aqui)"),
    "abortada": ("process-stop-symbolic", "warning", " (você desistiu aqui)"),
}
PAGINAS = (
    ("inicio", "Início", "go-home-symbolic"),
    ("tutorial", "Tutorial guiado", "help-browser-symbolic"),
    ("diagnostico", "Diagnóstico", "utilities-system-monitor-symbolic"),
    ("preparacao", "Preparação", "view-list-symbolic"),
    ("recuperacao", "Recuperação", "media-flash-symbolic"),
    ("pos", "Pós-recuperação", "emblem-default-symbolic"),
    ("registros", "Registros", "text-x-generic-symbolic"),
)
DESFECHO_BOM = ("concluida", "check_rom", "check_programmer")


def rotulo(texto="", classes=(), selecionavel=False, **kw):
    r = Gtk.Label(label=texto, xalign=0, wrap=True, wrap_mode=Pango.WrapMode.WORD_CHAR,
                  selectable=selecionavel, **kw)
    for c in classes:
        r.add_css_class(c)
    return r


def margens(w, m=12):
    w.set_margin_top(m), w.set_margin_bottom(m), w.set_margin_start(m), w.set_margin_end(m)
    return w


class GraficoVelocidade(Gtk.Widget):
    """Barras de leitura e escrita de cada teste de velocidade (cada linha na sua propria escala,
    para o aleatorio de fila 1 nao sumir ao lado do sequencial). No sequencial, um traco marca a
    velocidade da ficha tecnica. Desenhado com o snapshot do GTK (sem cairo)."""
    LEITURA, ESCRITA = "#3584e4", "#2ec27e"

    def __init__(self):
        super().__init__(hexpand=True, height_request=300)
        self.medidas = {}
        self.update_property([Gtk.AccessibleProperty.LABEL], ["Gráfico da velocidade do disco"])

    def definir(self, medidas):
        self.medidas = {c: (mbs, iops) for c, _r, mbs, iops in medidas}
        texto = "; ".join(f"{r}: {mbs:.0f} MB/s" for _c, r, mbs, _i in medidas)
        self.update_property([Gtk.AccessibleProperty.DESCRIPTION], [texto or "sem medidas"])
        self.queue_draw()

    @staticmethod
    def _cor(texto, alfa=1.0):
        c = Gdk.RGBA()
        c.parse(texto)
        c.alpha = alfa
        return c

    def _texto(self, sn, x, y, texto, cor, negrito=False, direita=False, tamanho=10):
        cam = self.create_pango_layout(texto)
        cam.set_font_description(Pango.FontDescription.from_string(f"Sans {'Bold ' if negrito else ''}{tamanho}"))
        w, h = cam.get_pixel_size()
        sn.save()
        sn.translate(Graphene.Point().init(x - w if direita else x, y - h / 2))
        sn.append_layout(cam, cor)
        sn.restore()

    def _ret(self, sn, cor, x, y, w, h):
        sn.append_color(cor, Graphene.Rect().init(x, y, w, h))

    def do_snapshot(self, sn):
        largura, altura = self.get_width(), self.get_height()
        frente = self.get_color()
        fraco = self._cor("#888888")
        le, es = self._cor(self.LEITURA), self._cor(self.ESCRITA)
        x0, topo, barra_h = 4, 30, 22
        self._ret(sn, le, x0, 6, 12, 12)
        self._texto(sn, x0 + 18, 12, "Leitura", frente)
        self._ret(sn, es, x0 + 92, 6, 12, 12)
        self._texto(sn, x0 + 110, 12, "Escrita", frente)
        self._ret(sn, frente, largura - 112, 4, 2, 16)
        self._texto(sn, largura - 4, 12, "ficha técnica", fraco, direita=True, tamanho=9)
        bloco = (altura - topo) / len(J.GRAFICO_VELOCIDADE)
        larg = max(40, largura - x0 - 190)
        for i, (titulo, c_le, c_es) in enumerate(J.GRAFICO_VELOCIDADE):
            y = topo + i * bloco
            self._texto(sn, x0, y + 10, titulo, frente, negrito=True)
            valores = [self.medidas.get(c_le), self.medidas.get(c_es)]
            refs = [J.REFERENCIA_VELOCIDADE.get(c_le), J.REFERENCIA_VELOCIDADE.get(c_es)]
            escala = max([v[0] for v in valores if v] + [r for r in refs if r] + [1]) * 1.12
            for k, (v, ref, cor) in enumerate(zip(valores, refs, (le, es))):
                yb = y + 22 + k * (barra_h + 6)
                self._ret(sn, self._cor("#888888", 0.18), x0, yb, larg, barra_h)
                if v:
                    self._ret(sn, cor, x0, yb, max(2, larg * v[0] / escala), barra_h)
                    texto = f"{v[0]:,.0f} MB/s".replace(",", ".")
                    if titulo.startswith("Aleatório"):
                        texto += f" · {v[1]:,.0f} IOPS".replace(",", ".")
                    self._texto(sn, x0 + larg + 8, yb + barra_h / 2, texto, frente, negrito=True)
                else:
                    self._texto(sn, x0 + larg + 8, yb + barra_h / 2, "—", fraco)
                if ref:
                    self._ret(sn, frente, x0 + larg * ref / escala - 1, yb - 3, 2, barra_h + 6)


class VisorRegistro(Gtk.Box):
    """Registro em texto: fonte monoespacada, destaque por marca, filtro e rolagem automatica que
    para quando a pessoa rola para cima (e volta quando ela desce ate o fim)."""

    def __init__(self, compacto=False, altura=None):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.linhas, self.termo, self.colado = [], "", True
        barra = Gtk.Box(spacing=8, visible=not compacto)
        self.busca = Gtk.SearchEntry(placeholder_text="Filtrar o registro…", hexpand=True)
        self.busca.connect("search-changed", self._filtrou)
        self.contagem = Gtk.Label(css_classes=["dim-label", "caption"])
        self.botao_fim = Gtk.Button(icon_name="go-bottom-symbolic", tooltip_text="Ir para o fim e seguir o registro")
        self.botao_fim.update_property([Gtk.AccessibleProperty.LABEL], ["Ir para o fim do registro"])
        self.botao_fim.connect("clicked", lambda *_: self._cola())
        for w in (self.busca, self.contagem, self.botao_fim):
            barra.append(w)
        self.append(barra)

        self.texto = Gtk.TextView(editable=False, cursor_visible=False, monospace=True,
                                  wrap_mode=Gtk.WrapMode.WORD_CHAR, left_margin=8, right_margin=8,
                                  top_margin=6, bottom_margin=6)
        self.texto.update_property([Gtk.AccessibleProperty.LABEL], ["Registro"])
        self.buf = self.texto.get_buffer()
        negrito = ("erro", "hold", "etapa", "ok")
        self.tags = {m: self.buf.create_tag(m, weight=Pango.Weight.BOLD if m in negrito else Pango.Weight.NORMAL)
                     for m in CORES}
        Adw.StyleManager.get_default().connect("notify::dark", lambda *_: self._cores())
        self._cores()
        self.rolagem = Gtk.ScrolledWindow(vexpand=altura is None, hexpand=True, child=self.texto)
        if altura:
            self.rolagem.set_min_content_height(altura)
            self.rolagem.set_max_content_height(altura)
        self.rolagem.add_css_class("card")
        self.adj = self.rolagem.get_vadjustment()
        self.adj.connect("value-changed", self._rolou)
        self.adj.connect("changed", self._cresceu)
        self.append(self.rolagem)

    def _cores(self):
        escuro = Adw.StyleManager.get_default().get_dark()
        for marca, tag in self.tags.items():
            tag.set_property("foreground", CORES[marca][1 if escuro else 0])

    # rolagem automatica
    def _no_fim(self):
        return self.adj.get_value() >= self.adj.get_upper() - self.adj.get_page_size() - 2

    def _rolou(self, *_):
        self.colado = self._no_fim()

    def _cresceu(self, *_):
        if self.colado:
            self.adj.set_value(self.adj.get_upper() - self.adj.get_page_size())

    def _cola(self):
        self.colado = True
        self._cresceu()

    # conteudo
    def _insere(self, linhas):
        fim = self.buf.get_end_iter()
        i = 0
        while i < len(linhas):  # junta linhas seguidas com a mesma marca numa insercao so
            marca, j = linhas[i][1], i
            while j < len(linhas) and linhas[j][1] == marca:
                j += 1
            texto = "".join(t + "\n" for t, _ in linhas[i:j])
            if marca in self.tags:
                self.buf.insert_with_tags(fim, texto, self.tags[marca])
            else:
                self.buf.insert(fim, texto)
            i = j

    def _conta(self):
        if self.termo:
            visiveis = len(J.filtra(self.linhas, self.termo))
            self.contagem.set_label(f"{visiveis} de {len(self.linhas)} linhas")
        else:
            self.contagem.set_label(f"{len(self.linhas)} linhas")

    def acrescentar(self, novas):
        self.linhas.extend(novas)
        self._insere(J.filtra(novas, self.termo))
        self._conta()

    def definir(self, linhas):
        self.linhas = list(linhas)
        self.buf.set_text("")
        self._insere(J.filtra(self.linhas, self.termo))
        self._conta()
        self._cola()

    def limpar(self):
        self.definir([])

    def _filtrou(self, entrada):
        self.termo = entrada.get_text()
        self.definir(self.linhas)


class Janela(Adw.ApplicationWindow):
    def __init__(self, app, pastas=None, estado=None):
        super().__init__(application=app, title="Recuperação de SSD IG5236",
                         default_width=1180, default_height=820)
        self.modelo = J.Modelo()
        self.regra = J.RegraRun()
        self.estado = estado or J.Estado.carregar()
        self.agente = J.agente_polkit()
        self.conexao = J.Conexao(lambda: self.modelo.ultimo, pastas=pastas, avisar=self._avisado)
        self._conexao = "procurando"
        self._agendado = False          # ja ha um _drena na fila da interface
        self._lock_agenda = threading.Lock()
        self._pode_fechar = False
        self._lancados = []             # executores simulados lancados por esta janela
        self._chave_painel = None       # (pid, id) do pedido desenhado no painel
        self._diag_rodando = False
        self._jumpers, self._diag_visto = [], False
        self._ocupado = False           # ha uma acao em andamento (com ou sem senha)
        self._lancando = False          # um executor foi lancado e o "ola" ainda nao chegou
        self._botoes_acao = []          # botoes que ficam desabilitados enquanto ha acao
        self._figuras = []              # (Gtk.Picture, nome): redesenhadas quando o tema muda
        self._repetir = None            # refaz a ultima acao (botao "Tentar de novo")
        self._extra = None              # acao do botao extra do painel de acoes
        self._linhas_acao = queue.SimpleQueue()
        self.itens, self.devs = [], []  # ultimo diagnostico
        self.falhas = set()             # passos da Preparacao cuja ultima tentativa falhou
        self.fw_embutido = False        # a conferencia disse que o firmware veio no aplicativo
        self.tela = "inicio"            # tela do assistente quando nao ha executor
        self.dev_escolhido = self.estado["dispositivo"]
        self._dinamicas = {}            # grupo -> linhas criadas a cada diagnostico
        self.cauda_f3, self.f3_ativo, self._f3_conta = None, False, 0
        self._salvou_fim = False

        self.avisos = Adw.ToastOverlay()
        self.set_content(self.avisos)
        self.divisao = Adw.NavigationSplitView(min_sidebar_width=210, max_sidebar_width=260)
        self.avisos.set_child(self.divisao)
        ponto = Adw.Breakpoint.new(Adw.BreakpointCondition.parse("max-width: 720sp"))
        ponto.add_setter(self.divisao, "collapsed", True)
        self.add_breakpoint(ponto)

        # barra lateral
        self.lista_paginas = Gtk.ListBox(selection_mode=Gtk.SelectionMode.SINGLE)
        self.lista_paginas.add_css_class("navigation-sidebar")
        for i, (nome, titulo, icone) in enumerate(PAGINAS, 1):
            caixa = Gtk.Box(spacing=10)
            caixa.append(Gtk.Image(icon_name=icone))
            caixa.append(Gtk.Label(label=titulo, xalign=0, hexpand=True))
            caixa.append(Gtk.Label(label=f"Ctrl+{i}", css_classes=["dim-label", "caption"]))
            linha = Gtk.ListBoxRow(child=margens(caixa, 6))
            linha.nome = nome
            self.lista_paginas.append(linha)
        lateral = Adw.ToolbarView(content=Gtk.ScrolledWindow(child=self.lista_paginas,
                                                              hscrollbar_policy=Gtk.PolicyType.NEVER))
        lateral.add_top_bar(Adw.HeaderBar())
        self.divisao.set_sidebar(Adw.NavigationPage(title="SSD IG5236", child=lateral))

        # conteudo
        self.pilha = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE, vexpand=True)
        for nome, construir in (("inicio", self._pagina_inicio), ("tutorial", self._pagina_tutorial),
                                ("diagnostico", self._pagina_diagnostico),
                                ("preparacao", self._pagina_preparacao), ("recuperacao", self._pagina_recuperacao),
                                ("pos", self._pagina_pos), ("registros", self._pagina_registros)):
            self.pilha.add_named(construir(), nome)
        self.titulo = Adw.WindowTitle(title="", subtitle="")
        barra = Adw.HeaderBar(title_widget=self.titulo)
        conteudo = Adw.ButtonContent(icon_name="format-justify-left-symbolic", label="_Console", use_underline=True)
        self.b_console = Gtk.ToggleButton(child=conteudo, tooltip_text="Mostrar os registros em texto, ao vivo (F12)")
        self.b_console.connect("toggled", self._seguro(lambda *_: self._aplica_console()))
        barra.pack_end(self.b_console)
        self.faixa = Gtk.Label(wrap=True, justify=Gtk.Justification.CENTER, visible=False)
        self.faixa.add_css_class("faixa-simulacao")
        corpo = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        for w in (self.faixa, self.pilha, self._painel_acao()):
            corpo.append(w)
        principal = Adw.ToolbarView(content=corpo)
        principal.add_top_bar(barra)
        self.divisao.set_content(Adw.NavigationPage(title="Recuperação", child=principal))

        # atalhos: Ctrl+1..6 trocam de pagina
        atalhos = Gtk.ShortcutController(scope=Gtk.ShortcutScope.GLOBAL)
        for i, (nome, _t, _i) in enumerate(PAGINAS, 1):
            atalhos.add_shortcut(Gtk.Shortcut.new(
                Gtk.ShortcutTrigger.parse_string(f"<Control>{i}"),
                Gtk.CallbackAction.new(self._seguro(lambda *_a, n=nome: self._mostra_pagina(n) or True, True))))
        atalhos.add_shortcut(Gtk.Shortcut.new(
            Gtk.ShortcutTrigger.parse_string("F12"),
            Gtk.CallbackAction.new(self._seguro(lambda *_a: self.b_console.set_active(not self.b_console.get_active())
                                                or True, True))))
        self.add_controller(atalhos)
        Adw.StyleManager.get_default().connect("notify::dark", self._seguro(lambda *_: self._pinta_figuras()))

        self.lista_paginas.connect("row-selected", self._seguro(self._pagina_escolhida))
        self.connect("close-request", self._seguro(self._quer_fechar, True))
        self._mostra_pagina(J.pagina_inicial(self.estado))
        self._estado_conexao("procurando", "")
        self._atualiza_dispositivos()
        self._atualiza_pos()
        self._atualiza_fluxo()
        self.conexao.iniciar()
        GLib.timeout_add_seconds(2, self._seguro(self._recolhe_lancados))
        GLib.timeout_add_seconds(3, self._seguro(self._segue_f3))
        self._verificar()
        self._consulta_f3()
        if self.estado.problema:
            print(f"estado salvo ignorado ({self.estado.problema}); comecando do zero", file=sys.stderr)

    # ------------------------------------------------------------ a prova de falhas
    def _seguro(self, f, padrao=False):
        """Embrulha um callback: uma excecao vira um aviso na tela (e o detalhe vai para o
        console), em vez de derrubar a janela ou deixar um botao preso."""
        def chamado(*a, **kw):
            try:
                return f(*a, **kw)
            except Exception as e:
                traceback.print_exc()
                try:
                    self._ocupado = self._ocupado and self._thread_acao_viva()
                    self._trava()
                    self.aviso(f"Algo não funcionou nesta tela ({type(e).__name__}). Tente de novo; se repetir, "
                               "feche e abra o aplicativo.")
                except Exception:
                    pass
                return padrao
        return chamado

    def _thread_acao_viva(self):
        t = getattr(self, "_thread_acao", None)
        return t is not None and t.is_alive()

    def _depois(self, f, *a):
        GLib.idle_add(self._seguro(f), *a)

    # ------------------------------------------------------------ utilidades
    def aviso(self, texto):
        self.avisos.add_toast(Adw.Toast(title=texto, timeout=6))

    def _botao(self, texto, ao_clicar, classe=None, acao=False, **kw):
        """Botao com atalho (o '_' no texto marca a letra do Alt+letra). Com acao=True, fica
        desabilitado enquanto outra acao esta em andamento (use _pode para habilitar)."""
        b = Gtk.Button(label=texto, use_underline=True, valign=Gtk.Align.CENTER, **kw)
        if classe:
            b.add_css_class(classe)
        b.connect("clicked", self._seguro(lambda *_: ao_clicar()))
        if acao:
            b.quer = kw.get("sensitive", True)
            self._botoes_acao.append(b)
            b.set_sensitive(b.quer and not self._travado())
        return b

    def _travado(self):
        return self._ocupado or self._lancando

    def _pode(self, botao, pode):
        botao.quer = bool(pode)
        botao.set_sensitive(botao.quer and not self._travado())

    def _trava(self):
        """Aplica o estado ocupado/livre a todos os botoes de acao ainda na janela."""
        self._botoes_acao = [b for b in self._botoes_acao if b.get_root() is not None]
        for b in self._botoes_acao:
            b.set_sensitive(b.quer and not self._travado())

    def _pinta_figuras(self):
        escuro = Adw.StyleManager.get_default().get_dark()
        for figura, nome in self._figuras:
            try:
                dados = J.svg_para_tema(nome, escuro)
                figura.set_paintable(Gdk.Texture.new_from_bytes(GLib.Bytes.new(dados)))
            except (OSError, GLib.Error) as e:
                print(f"ilustracao {nome} nao carregou: {e}", file=sys.stderr)

    def _figura(self, nome, altura=170):
        """Ilustracao de tools/ilustracoes (SVG proprio), na cor do tema e com texto alternativo."""
        figura = Gtk.Picture(can_shrink=True, content_fit=Gtk.ContentFit.CONTAIN, height_request=altura,
                             hexpand=True, alternative_text=J.ILUSTRACAO.get(nome, ""))
        self._figuras.append((figura, nome))
        try:
            dados = J.svg_para_tema(nome, Adw.StyleManager.get_default().get_dark())
            figura.set_paintable(Gdk.Texture.new_from_bytes(GLib.Bytes.new(dados)))
        except (OSError, GLib.Error) as e:
            print(f"ilustracao {nome} nao carregou: {e}", file=sys.stderr)
        return figura

    def _pergunta(self, titulo, corpo, botao, ao_confirmar, destrutivo=True, digitar=None):
        """Confirmacao em dialogo; so chama ao_confirmar() se a pessoa escolher o botao. Com
        'digitar', o botao so habilita depois de a pessoa digitar exatamente esse texto."""
        d = Adw.AlertDialog(heading=titulo, body=corpo)
        d.add_response("voltar", "Voltar")
        d.add_response("sim", botao)
        d.set_response_appearance("sim", Adw.ResponseAppearance.DESTRUCTIVE if destrutivo
                                  else Adw.ResponseAppearance.SUGGESTED)
        d.set_default_response("voltar")
        d.set_close_response("voltar")
        if digitar:
            entrada = Gtk.Entry(placeholder_text=f"Digite {digitar}",
                                input_hints=Gtk.InputHints.NO_SPELLCHECK | Gtk.InputHints.NO_EMOJI)
            entrada.update_property([Gtk.AccessibleProperty.LABEL], [f"Digite {digitar} para confirmar"])
            entrada.connect("changed", lambda e: d.set_response_enabled("sim", J.nome_confere(e.get_text(), digitar)))
            d.set_extra_child(entrada)
            d.set_response_enabled("sim", False)
        d.choose(self, None, self._seguro(lambda dlg, res: dlg.choose_finish(res) == "sim" and ao_confirmar()))

    def _erro(self, titulo, corpo):
        d = Adw.AlertDialog(heading=titulo, body=corpo)
        d.add_response("ok", "Fechar")
        d.present(self)

    def _mostra_pagina(self, nome):
        for linha in self.lista_paginas:
            if linha.nome == nome:
                self.lista_paginas.select_row(linha)

    def _pagina_escolhida(self, _lista, linha):
        if linha is None:
            return
        self.pilha.set_visible_child_name(linha.nome)
        self.titulo.set_title(next(t for n, t, _ in PAGINAS if n == linha.nome))
        self.divisao.set_show_content(True)
        if linha.nome == "registros":
            self._lista_registros()

    def _troca_linhas(self, grupo, linhas):
        """Substitui as linhas que esta janela pos em 'grupo' (as do ultimo diagnostico)."""
        for linha in self._dinamicas.get(grupo, ()):
            grupo.remove(linha)
        self._dinamicas[grupo] = list(linhas)
        for linha in linhas:
            grupo.add(linha)

    def _vazio(self, icone, titulo, descricao, figura=None, botao=None):
        """Estado vazio com orientacao: icone grande, o que houve e o que fazer."""
        caixa = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10, margin_top=12, margin_bottom=12)
        img = Gtk.Image(icon_name=icone, pixel_size=48)
        img.add_css_class("dim-label")
        caixa.append(img)
        caixa.append(Gtk.Label(label=titulo, wrap=True, justify=Gtk.Justification.CENTER, css_classes=["title-3"]))
        caixa.append(Gtk.Label(label=descricao, wrap=True, justify=Gtk.Justification.CENTER, css_classes=["dim-label"]))
        if figura:
            caixa.append(self._figura(figura, 150))
        if botao:
            botao.set_halign(Gtk.Align.CENTER)
            botao.add_css_class("pill")
            caixa.append(botao)
        return caixa

    def _icone(self, nome, classe, tamanho=28, descricao=None):
        img = Gtk.Image(icon_name=nome, pixel_size=tamanho)
        img.add_css_class(classe)
        if descricao:
            img.update_property([Gtk.AccessibleProperty.LABEL], [descricao])
        return img

    def _rodape(self, *botoes):
        """Linha de botoes de uma tela: o principal a direita."""
        caixa = Gtk.Box(spacing=12, halign=Gtk.Align.CENTER, margin_top=6, margin_bottom=18)
        for b in botoes:
            b.add_css_class("pill")
            caixa.append(b)
        return caixa

    # ------------------------------------------------------------ acoes (com ou sem senha)
    def _painel_acao(self):
        """Painel no pe da janela: o que esta sendo feito, progresso, registro ao vivo e resultado."""
        self.revela_acao = Gtk.Revealer(transition_type=Gtk.RevealerTransitionType.SLIDE_UP)
        caixa = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        caixa.add_css_class("painel-acao")
        topo = Gtk.Box(spacing=10)
        self.icone_acao = Gtk.Image(icon_name="content-loading-symbolic", pixel_size=24)
        self.titulo_acao = rotulo(classes=("heading",), hexpand=True)
        self.b_extra = self._botao("", lambda: self._extra and self._extra(), "suggested-action", visible=False)
        self.b_repetir = self._botao("Tentar de novo", lambda: self._repetir and self._repetir(), visible=False)
        self.b_fechar_acao = self._botao("Fechar", lambda: self.revela_acao.set_reveal_child(False), visible=False)
        for w in (self.icone_acao, self.titulo_acao):
            topo.append(w)
        botoes = Gtk.Box(spacing=8, halign=Gtk.Align.END)
        for w in (self.b_repetir, self.b_extra, self.b_fechar_acao):
            botoes.append(w)
        self.texto_acao = rotulo(visible=False)
        self.barra_acao = Gtk.ProgressBar()
        self.barra_acao.update_property([Gtk.AccessibleProperty.LABEL], ["Andamento da ação"])
        self.visor_acao = VisorRegistro(compacto=True, altura=130)
        self.visor_acao.set_visible(False)  # aparece sozinho quando a acao escreve algo
        for w in (topo, self.texto_acao, self.barra_acao, self.visor_acao, botoes):
            caixa.append(w)
        self.revela_acao.set_child(caixa)
        return self.revela_acao

    def _acao(self, descricao, montar, senha=False, ao_ok=None, ao_fim=None, passo=None, repetir=True,
              timeout=None, matar=True, sem_json=False):
        """Roda uma acao numa thread, com registro ao vivo e resultado no painel. 'montar' devolve
        a linha de comando (janela_modelo.comando_root/comando_usuario). Depois de qualquer
        resultado os botoes voltam e o diagnostico e refeito."""
        if self._ocupado:
            self.aviso("Espere a ação em andamento terminar.")
            return
        try:
            cmd = montar()
        except ValueError as e:
            self._erro("Não foi possível começar", str(e))
            return
        self._ocupado = True
        self._fracao_acao = None
        self._trava()
        self._repetir = (lambda: self._acao(descricao, montar, senha, ao_ok, ao_fim, passo, repetir, timeout, matar,
                                             sem_json)) \
            if repetir else None
        self._extra = None
        self.titulo_acao.set_label(f"{descricao}…")
        self.icone_acao.set_from_icon_name("content-loading-symbolic")
        self.icone_acao.set_css_classes([])
        self.texto_acao.set_label(f"Atenção: {J.texto_senha(self.agente)}." if senha else "")
        self.texto_acao.set_visible(senha)
        for b in (self.b_extra, self.b_repetir, self.b_fechar_acao):
            b.set_visible(False)
        self.barra_acao.set_visible(True)
        self.visor_acao.limpar()
        self._mostra_visor_acao()
        self.revela_acao.set_reveal_child(True)
        inicio = time.monotonic()

        def pulsa():
            if not self._ocupado:
                return False
            if self._fracao_acao is None:  # sem porcentagem conhecida, a barra so pulsa
                self.barra_acao.pulse()
            if senha and 60 < time.monotonic() - inicio < 61:
                self.texto_acao.set_label("Ainda esperando a senha. Procure a janela de senha do sistema (ela pode "
                                          "estar atrás desta). Se não houver nenhuma, este sistema não tem o pedido "
                                          "de senha gráfico.")
            return True

        GLib.timeout_add(150, self._seguro(pulsa))

        def linha(texto):
            self._linhas_acao.put(texto)
            GLib.idle_add(self._seguro(self._drena_acao))

        def trabalho():
            try:
                r = J.rodar_acao(cmd, ao_linha=linha, timeout=timeout, matar=matar, sem_json=sem_json)
            except Exception as e:  # rodar_acao nao levanta; isto e so a ultima rede
                r = {"ok": False, "cancelado": False, "tempo_esgotado": False, "log": [], "dados": {},
                     "mensagem": f"Erro inesperado: {type(e).__name__}: {e}"}
            GLib.idle_add(self._seguro(self._acao_pronta), descricao, r, ao_ok, ao_fim, passo)

        self._thread_acao = threading.Thread(target=trabalho, name="acao", daemon=True)
        self._thread_acao.start()

    def _drena_acao(self):
        novas = []
        while True:
            try:
                novas.append(self._linhas_acao.get_nowait())
            except queue.Empty:
                break
        fracoes = [f for f in map(J.progresso_da_linha, novas) if f is not None]
        if fracoes:
            self._fracao_acao = fracoes[-1]
            self.barra_acao.set_fraction(fracoes[-1])
        novas = [t for t in novas if J.progresso_da_linha(t) is None]
        if novas:
            self.visor_acao.acrescentar([(t, J.classifica(t)) for t in novas])
        self._mostra_visor_acao()
        return False

    def _mostra_visor_acao(self):
        """O registro da acao so aparece com o Console ligado (e quando tem algo)."""
        self.visor_acao.set_visible(self._console() and bool(self.visor_acao.linhas))

    def _console(self):
        b = getattr(self, "b_console", None)
        return bool(b and b.get_active())

    def _aplica_console(self):
        """Liga/desliga os registros em texto de todas as telas (a parte visual fica sempre)."""
        self._mostra_visor_acao()
        self.visor_f3.set_visible(self._console() and bool(self.visor_f3.linhas))
        self._atualiza_fluxo()

    def _acao_pronta(self, descricao, r, ao_ok, ao_fim, passo):
        self._ocupado = False
        try:
            self._drena_acao()
            tipo, titulo, texto = J.resultado_simples(r, descricao)
            self.titulo_acao.set_label(titulo)
            self.texto_acao.set_label(texto)
            self.texto_acao.set_visible(True)
            self.barra_acao.set_visible(False)
            icone, classe = {"ok": ("object-select-symbolic", "success"),
                             "cancelado": ("dialog-information-symbolic", "dim-label"),
                             "tempo": ("dialog-warning-symbolic", "warning"),
                             "rede": ("network-offline-symbolic", "warning")}.get(tipo, ("dialog-error-symbolic", "error"))
            self.icone_acao.set_from_icon_name(icone)
            self.icone_acao.set_css_classes([classe])
            self.b_fechar_acao.set_visible(True)
            self.b_repetir.set_visible(tipo != "ok" and self._repetir is not None)
            if tipo == "erro" and r["log"]:
                self.visor_acao.acrescentar([(t, J.classifica(t)) for t in r["log"][-20:]
                                             if (t, J.classifica(t)) not in self.visor_acao.linhas
                                             and J.progresso_da_linha(t) is None])
                self._mostra_visor_acao()
            if passo:
                (self.falhas.discard if tipo == "ok" else self.falhas.add)(passo)
            if tipo == "ok" and ao_ok:
                ao_ok(r)
            if ao_fim:
                ao_fim(r)
        finally:
            self._trava()
            self._verificar()
            self._atualiza_fluxo()
        return False

    def _oferece(self, rotulo_botao, acao):
        """Mostra o botao extra do painel de acoes (um proximo passo depois do resultado)."""
        self._extra = acao
        self.b_extra.set_label(rotulo_botao)
        self.b_extra.set_visible(True)

    # ---- as acoes da Preparacao
    def _faz(self, acao):
        """Botao de um item do diagnostico ou de um passo: roda a acao que o resolve."""
        if acao == "dependencias":
            self._instalar()
        elif acao == "baixar-upstream":
            self._acao("Baixar o projeto de base", lambda: J.comando_usuario("baixar-upstream"),
                       passo="upstream", timeout=900)
        elif acao == "baixar-firmware":
            self._acao("Baixar e conferir o firmware", lambda: J.comando_usuario("baixar-firmware"),
                       ao_fim=self._firmware_falhou, passo="firmware", timeout=1800)
        elif acao == "importar-firmware":
            self._escolher_firmware()
        elif acao == "iommufd":
            self._acao("Ativar o acesso direto ao SSD", lambda: J.comando_root("iommufd"), senha=True,
                       passo="iommufd", timeout=900, matar=False)
        elif acao == "preparar":
            sits = [s for s in (J.situacao_dispositivo(d) for d in self.devs) if "preparar" in s["acoes"]]
            if len(sits) == 1 and not sits[0]["bloqueio"]:
                self._ligar_vfio(sits[0])
            else:
                self._mostra_pagina("preparacao")

    def _firmware_falhou(self, r):
        """O site de origem sai do ar com frequencia: oferece os outros dois caminhos."""
        if not r["ok"] and not r["cancelado"]:
            self.texto_acao.set_label(self.texto_acao.get_label() + " O site de origem costuma ficar fora do ar. "
                                      "Você pode tentar de novo mais tarde, ou baixar pelo navegador e escolher o "
                                      "arquivo (os botões estão no passo “Obter o firmware”).")
            self._oferece("Abrir a página de download", self._abrir_download)

    def _instalar(self, multiverse=False):
        def fim(r):
            if r["dados"].get("falta_unrar") and not multiverse:
                self.titulo_acao.set_label("Instalar os programas necessários: falta um")
                self.texto_acao.set_label("Faltou um programa (unrar) que fica num repositório opcional do Ubuntu, o "
                                          "“multiverse”. O aplicativo pode habilitar esse repositório e instalar.")
                self._oferece("Habilitar e instalar", lambda: self._pergunta(
                    "Habilitar o repositório multiverse?",
                    "O multiverse é um repositório oficial do Ubuntu com programas de licença restrita. Ele passa a "
                    "ficar habilitado neste sistema. Só o programa que falta (unrar) será instalado dele.",
                    "Habilitar e instalar", lambda: self._instalar(True), destrutivo=False))

        self._acao("Instalar os programas necessários", lambda: J.comando_root("dependencias", multiverse=multiverse),
                   senha=True, ao_fim=fim, passo="dependencias", timeout=3600, matar=False)

    def _abrir_download(self):
        def abre():
            Gtk.UriLauncher.new(J.URL_FIRMWARE).launch(self, None, self._seguro(self._lancou_uri))

        self._pergunta("Abrir a página de download do firmware?", J.TEXTO_FIRMWARE + "\n\nEndereço: " + J.URL_FIRMWARE,
                       "Abrir no navegador", abre, destrutivo=False)

    def _lancou_uri(self, lancador, resultado):
        try:
            lancador.launch_finish(resultado)
        except GLib.Error as e:
            self._erro("Não consegui abrir o navegador", f"Abra você mesmo este endereço: {J.URL_FIRMWARE}\n\n({e.message})")

    def _escolher_firmware(self):
        filtro = Gtk.FileFilter(name="Arquivo de firmware (.rar)")
        filtro.add_pattern("*.rar")
        filtro.add_pattern("*.RAR")
        filtros = Gio.ListStore.new(Gtk.FileFilter)
        filtros.append(filtro)
        dialogo = Gtk.FileDialog(title=f"Escolha o arquivo {J.ARQUIVO_FIRMWARE}", modal=True, filters=filtros,
                                 default_filter=filtro)
        pasta = GLib.get_user_special_dir(GLib.UserDirectory.DIRECTORY_DOWNLOAD)
        if pasta and os.path.isdir(pasta):
            dialogo.set_initial_folder(Gio.File.new_for_path(pasta))
        dialogo.open(self, None, self._seguro(self._firmware_escolhido))

    def _firmware_escolhido(self, dialogo, resultado):
        try:
            arquivo = dialogo.open_finish(resultado)
        except GLib.Error:
            return  # a pessoa fechou o dialogo
        caminho = arquivo.get_path() if arquivo else None
        if not caminho:
            self._erro("Arquivo fora do computador", "Copie o arquivo para uma pasta do computador (por exemplo, "
                                                     "Downloads) e escolha de novo.")
            return
        self._acao("Conferir e importar o firmware", lambda: J.comando_usuario("importar-firmware", rar=caminho),
                   passo="firmware", timeout=600)

    def _ligar_vfio(self, s):
        corpo = (f"O SSD {s['titulo']} será tirado do uso normal do sistema e reservado para a recuperação.\n\n"
                 "Ele SOME da lista de discos até você devolvê-lo ou reiniciar o computador. Nada é gravado no SSD "
                 "nesta ação.\n\nDepois dela, não deixe o computador parado: siga direto para a Recuperação.")
        botao = "Preparar o SSD"
        if s["aceitar_id"]:
            corpo = (f"ATENÇÃO: a identificação deste dispositivo não é a de um SSD travado ({J.ID_ROM}). Ele "
                     "provavelmente já tem o firmware completo e pode estar SAUDÁVEL, com dados. Só continue se "
                     "você tem certeza de que é o disco a recuperar.\n\n") + corpo
            botao = "Preparar mesmo assim"
        self._pergunta("Preparar o SSD para a recuperação?", corpo, botao,
                       lambda: (self.regra.invalidar(),
                                self._acao("Preparar o SSD",
                                           lambda: J.comando_root("preparar", dev=s["dev"], aceitar_id=s["aceitar_id"]),
                                           senha=True, passo="vfio", timeout=900, matar=False)),
                       destrutivo=s["aceitar_id"])

    def _devolver_nvme(self, s):
        self._pergunta("Devolver o SSD ao uso normal?",
                       f"O SSD {s['titulo']} deixa de estar reservado para a recuperação e volta a aparecer na lista "
                       "de discos. Se ele ainda está travado, volta a aparecer com cerca de 2 GB. Nada é gravado.",
                       "Devolver", lambda: (self.regra.invalidar(),
                                            self._acao("Devolver o SSD ao uso normal",
                                                       lambda: J.comando_root("desfazer", dev=s["dev"]),
                                                       senha=True, timeout=900, matar=False)),
                       destrutivo=False)

    # ------------------------------------------------------------ inicio (boas-vindas)
    def _pagina_inicio(self):
        pagina = Adw.PreferencesPage()
        grupo = Adw.PreferencesGroup()
        topo = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        icone = Gtk.Picture(can_shrink=True, content_fit=Gtk.ContentFit.CONTAIN, height_request=96,
                            alternative_text="Ícone do aplicativo")
        try:
            icone.set_paintable(Gdk.Texture.new_from_filename(J.ICONE))
        except GLib.Error as e:
            print(f"icone nao carregou: {e.message}", file=sys.stderr)
        topo.append(icone)
        topo.append(Gtk.Label(label="Recuperação de SSD IG5236", css_classes=["title-1"], wrap=True,
                              justify=Gtk.Justification.CENTER))
        topo.append(Gtk.Label(label="Traz de volta SSDs com controlador InnoGrit IG5236 que travaram e passaram a "
                                    "aparecer como “MN-5236”, com só 2 GB.", wrap=True,
                              justify=Gtk.Justification.CENTER, css_classes=["dim-label"]))
        grupo.add(topo)
        pagina.add(grupo)

        grupo = Adw.PreferencesGroup(title="Antes de começar")
        for icone_nome, classe, titulo, texto in (
                ("emblem-system-symbolic", "accent", "O que o aplicativo faz",
                 "Confere o computador, prepara o SSD, grava de novo o firmware dele e, no fim, ajuda a testar o "
                 "disco. Cada passo é um botão; o aplicativo mostra o que está acontecendo e pede confirmação antes "
                 "de qualquer coisa sem volta."),
                ("drive-harddisk-solidstate-symbolic", "accent", "O que você precisa",
                 "O SSD encaixado num slot M.2 da placa-mãe (adaptador USB não serve), o computador ligado na tomada, "
                 "internet para os primeiros passos e o arquivo de firmware, que o aplicativo ensina a obter."),
                ("dialog-warning-symbolic", "warning", "Os riscos",
                 "TODOS OS DADOS do SSD são apagados: a recuperação devolve o disco, não os arquivos. O método foi "
                 "testado em poucos discos e pode não funcionar no seu. Use por sua conta e risco.")):
            linha = Adw.ActionRow(title=titulo, subtitle=texto, use_markup=False, title_lines=0, subtitle_lines=0)
            linha.add_prefix(self._icone(icone_nome, classe, 32))
            grupo.add(linha)
        pagina.add(grupo)

        if not J.INSTALADO:
            grupo = Adw.PreferencesGroup(title="Instalar no sistema (recomendado)")
            linha = Adw.ActionRow(title="Instalar o aplicativo neste computador", subtitle=J.TEXTO_INSTALAR,
                                  use_markup=False, title_lines=0, subtitle_lines=0)
            linha.add_prefix(self._icone("system-software-install-symbolic", "accent", 32))
            linha.add_suffix(self._botao("_Instalar no sistema", self._instalar_no_sistema, acao=True,
                                         tooltip_text="Pede a senha"))
            grupo.add(linha)
            pagina.add(grupo)

        grupo = Adw.PreferencesGroup()
        grupo.add(self._figura("rom-mode.svg", 150))
        self.b_atalho = self._botao("Adicionar ao _menu de aplicativos", self._criar_atalho,
                                    visible=not J.atalho_dispensado(),
                                    tooltip_text="Cria um atalho para abrir este aplicativo pelo menu do sistema")
        grupo.add(self._rodape(self.b_atalho, self._botao("_Tutorial guiado", lambda: self._abre_tutorial(),
                                                          tooltip_text="Passo a passo ilustrado, aqui no aplicativo"),
                               self._botao("_Começar", self._comecar, "suggested-action")))
        pagina.add(grupo)
        return pagina

    def _instalar_no_sistema(self, sem_firmware=False):
        """Gera o pacote do aplicativo (sem senha) e, em seguida, instala-o (com senha)."""
        def gerado(r):
            arquivo = r["dados"].get("arquivo")
            self._acao("Instalar o aplicativo no sistema", lambda: J.comando_instalar_pacote(arquivo), senha=True,
                       ao_ok=instalado, repetir=False, timeout=1800, matar=False, sem_json=True)

        def falhou(r):
            if J.falta_firmware_no_pacote(r) and not sem_firmware:
                self.texto_acao.set_label("O firmware ainda não foi obtido, e o pacote completo precisa dele. Você "
                                          "pode obter o firmware primeiro (página Preparação) ou instalar o aplicativo "
                                          "sem o firmware e obtê-lo depois, pelo aplicativo instalado.")
                self._oferece("Instalar sem o firmware", lambda: self._instalar_no_sistema(True))

        def instalado(r):
            self.texto_acao.set_label("O aplicativo foi instalado e já aparece no menu de aplicativos. Esta janela "
                                      "será fechada para abrir o instalado.")
            self._oferece("Abrir o aplicativo instalado", self._abrir_instalado)

        self._acao("Preparar a instalação", lambda: J.comando_empacotar(sem_firmware), ao_ok=gerado, ao_fim=falhou,
                   timeout=900)

    def _abrir_instalado(self):
        if self.modelo.em_andamento() or self._ocupado or self._lancando:
            self.aviso("Espere o que está em andamento terminar antes de trocar para o aplicativo instalado.")
            return
        if not os.access(J.APP_INSTALADO, os.X_OK):
            self._erro("Não encontrei o aplicativo instalado", "Procure “Recuperação de SSD IG5236” no menu de "
                                                               "aplicativos.")
            return
        self.get_application().abrir_depois = J.APP_INSTALADO  # lancado depois de esta instancia sair
        self._pode_fechar = True
        self.close()

    def _comecar(self):
        self.estado.salvar(boas_vindas=True)
        self._mostra_pagina(J.pagina_inicial(self.estado))

    def _criar_atalho(self):
        try:
            J.criar_atalho()
        except (OSError, ValueError) as e:
            self._erro("Não consegui criar o atalho", f"O sistema não deixou gravar o atalho: {e}")
            return
        self.b_atalho.set_visible(False)
        self.aviso("Atalho criado: procure “Recuperação de SSD IG5236” no menu de aplicativos.")

    # ------------------------------------------------------------ diagnostico
    def _pagina_diagnostico(self):
        pagina = Adw.PreferencesPage()
        topo = Adw.PreferencesGroup()
        caixa = Gtk.Box(spacing=18)
        self.icone_resumo = Gtk.Image(icon_name="dialog-information-symbolic", pixel_size=64)
        textos = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4, hexpand=True, valign=Gtk.Align.CENTER)
        self.rotulo_resumo = rotulo("Ainda não verificado", classes=("title-2",))
        self.rotulo_resumo_sub = rotulo("Só leitura: confere o computador e o SSD. Não pede senha e não altera nada.",
                                        classes=("dim-label",))
        textos.append(self.rotulo_resumo)
        textos.append(self.rotulo_resumo_sub)
        self.botao_verificar = self._botao("_Verificar", self._verificar, "suggested-action")
        self.botao_verificar.add_css_class("pill")
        for w in (self.icone_resumo, textos, self.botao_verificar):
            caixa.append(w)
        topo.add(caixa)
        pagina.add(topo)
        pagina.add(self._grupo_jumper())
        self.grupo_devs = Adw.PreferencesGroup(title="SSD encontrado")
        self.grupo_itens = Adw.PreferencesGroup(title="O que foi conferido")
        pagina.add(self.grupo_devs)
        pagina.add(self.grupo_itens)
        return pagina

    def _verificar(self):
        if self._diag_rodando:
            self._diag_de_novo = True
            return
        self._diag_rodando, self._diag_de_novo = True, False
        self.botao_verificar.set_sensitive(False)
        self.rotulo_resumo.set_label("Verificando…")

        def trabalho():  # fora da thread da interface: le o sistema
            try:
                resultado = J.diagnosticar()
            except Exception as e:
                resultado = ([{"id": "diagnostico", "titulo": "O diagnóstico falhou", "estado": "erro",
                               "detalhe": f"{type(e).__name__}: {e}", "correcao": ""}], [], "O diagnóstico falhou.")
            embutido = False
            if J.INSTALADO:  # o pacote pode trazer o firmware: a conferencia diz se e o embutido
                try:
                    r = J.rodar_acao(J.comando_usuario("verificar-firmware"), timeout=120)
                    embutido = bool(r["ok"] and r["dados"].get("embutido") is True)
                except Exception:
                    embutido = False
            GLib.idle_add(self._seguro(self._diagnostico_pronto), *resultado, embutido)

        threading.Thread(target=trabalho, name="diagnostico", daemon=True).start()

    def _diagnostico_pronto(self, itens, devs, resumo, embutido=False):
        self._diag_rodando = False
        self.fw_embutido = embutido
        self.botao_verificar.set_sensitive(True)
        try:
            self.itens, self.devs = itens, devs
            pior, linhas = "ok", []
            for item in itens:
                if item["estado"] == "erro" or (item["estado"] == "aviso" and pior == "ok"):
                    pior = item["estado"]
                sub = "\n".join(x for x in (item["detalhe"], J.orientacao_do_item(item)) if x)
                linha = Adw.ActionRow(title=item["titulo"], subtitle=sub, use_markup=False,
                                      title_lines=0, subtitle_lines=0)
                icone, classe = ICONES_ESTADO[item["estado"]]
                linha.add_prefix(self._icone(icone, classe, 28, ROTULO_ESTADO[item["estado"]]))
                acao = J.acao_do_item(item)
                if acao:
                    linha.add_suffix(self._botao(J.ROTULO_ACAO[acao], lambda a=acao: self._faz(a),
                                                 "suggested-action", acao=True))
                linhas.append(linha)
            self._troca_linhas(self.grupo_itens, linhas)
            self.rotulo_resumo.set_label(resumo or "Diagnóstico concluído.")
            self.rotulo_resumo_sub.set_label(time.strftime("Verificado às %H:%M:%S. Só leitura: nada foi alterado."))
            icone, classe = ICONES_ESTADO[pior]
            self.icone_resumo.set_from_icon_name(icone)
            self.icone_resumo.set_css_classes([classe])
            self._diag_visto = True
            for d in devs:
                if isinstance(d, dict) and d.get("travado") and J.dev_valido(d.get("endereco")):
                    self.estado.viu_travado(d["endereco"])
            if J.jumper_resolvido(devs, self.estado):
                self.estado.esquece_jumper()
            self._atualiza_dispositivos()
            self._atualiza_pos()
            self._atualiza_jumper()
            self._atualiza_tutorial()
        finally:
            if self._diag_de_novo:
                self._verificar()
        return False

    def _linha_dispositivo(self, s, botoes=True):
        linha = Adw.ActionRow(title=s["titulo"], subtitle="\n".join(x for x in (s["detalhe"], s["estado"], s["bloqueio"]) if x),
                              use_markup=False, title_lines=0, subtitle_lines=0)
        linha.add_prefix(self._icone("drive-harddisk-solidstate-symbolic", "success" if s["pronto"] else "dim-label"))
        if botoes and "preparar" in s["acoes"]:
            linha.add_suffix(self._botao("Preparar o SSD", lambda: self._ligar_vfio(s), "suggested-action", acao=True,
                                         sensitive=not s["bloqueio"], tooltip_text=s["bloqueio"] or "Pede a senha"))
        if botoes and "desfazer" in s["acoes"]:
            linha.add_suffix(self._botao("Devolver ao uso normal", lambda: self._devolver_nvme(s), acao=True,
                                         tooltip_text="Pede a senha"))
        return linha

    def _atualiza_dispositivos(self):
        """Redesenha tudo que depende do ultimo diagnostico (passos e dispositivos)."""
        sits = [J.situacao_dispositivo(d) for d in self.devs]
        sem_ssd = lambda: self._vazio(
            "drive-harddisk-solidstate-symbolic", "Nenhum SSD InnoGrit encontrado",
            "O SSD precisa estar num slot M.2 da placa-mãe (ou num adaptador PCIe para M.2). Adaptador USB não "
            "serve. Desligue o computador, encaixe o SSD, ligue e clique em Verificar.", figura="ssd-slot.svg")
        # Diagnostico
        self._troca_linhas(self.grupo_devs, [self._linha_dispositivo(s, botoes=False) for s in sits] or [sem_ssd()])
        # Preparacao: passos
        passos = J.passos_preparacao(self.itens, self.devs, self.falhas, fw_embutido=self.fw_embutido)
        linhas = []
        for n, p in enumerate(passos, 1):
            icone, classe, estado = ICONES_PASSO[p["estado"]]
            linha = Adw.ActionRow(title=f"{n}. {p['titulo']}", use_markup=False, title_lines=0, subtitle_lines=0,
                                  subtitle="\n".join(x for x in (p["texto"], f"{estado}: {p['detalhe']}" if p["detalhe"] else estado) if x))
            linha.add_prefix(self._icone(icone, classe, 28, estado))
            if p["incluido"]:
                pass  # veio no aplicativo: nada a fazer
            elif p["id"] == "firmware":
                if p["estado"] != "feito":
                    linha.add_suffix(self._botao("Baixar e conferir", lambda: self._faz("baixar-firmware"),
                                                 "suggested-action", acao=True))
                    alternativas = Adw.ActionRow(
                        title="Se o download não funcionar", use_markup=False, title_lines=0, subtitle_lines=0,
                        subtitle="O site de origem sai do ar com frequência. Baixe pelo navegador e escolha o arquivo.")
                    alternativas.add_suffix(self._botao("Abrir a página de download", self._abrir_download))
                    alternativas.add_suffix(self._botao("Escolher um arquivo que já tenho…", self._escolher_firmware,
                                                        acao=True))
                    linhas.append(linha)
                    linhas.append(alternativas)
                    continue
            elif p["id"] == "vfio":
                pass  # os botoes ficam em cada SSD, logo abaixo
            elif p["estado"] != "feito":
                linha.add_suffix(self._botao({"dependencias": "Instalar", "upstream": "Baixar",
                                              "iommufd": "Ativar"}[p["id"]], lambda a=p["acao"]: self._faz(a),
                                             "suggested-action", acao=True))
            linhas.append(linha)
        self._troca_linhas(self.grupo_passos, linhas)
        feitos = [p["id"] for p in passos if p["estado"] == "feito"]
        if feitos != self.estado["passos"]:
            self.estado.salvar(passos=feitos)
        self._troca_linhas(self.grupo_prep_devs, [self._linha_dispositivo(s) for s in sits] or [sem_ssd()])
        prontos = [s for s in sits if s["pronto"]]
        falta = J.proximo_passo(passos)
        self.botao_prep_seguir.set_sensitive(bool(prontos))
        self.linha_prep_seguir.set_subtitle("Tudo pronto: pode seguir." if falta is None else
                                            f"Falta: {falta['titulo'].lower()}.")
        # Pos-recuperacao: devolver
        vfio = [s for s in sits if "desfazer" in s["acoes"]]
        self._troca_linhas(self.grupo_pos_devs, [self._linha_dispositivo(s) for s in vfio] or [
            Adw.ActionRow(title="Nenhum SSD reservado para a recuperação agora", subtitle="Nada a devolver.",
                          use_markup=False)])
        # Recuperacao: escolha do dispositivo
        if self.dev_escolhido not in [s["dev"] for s in prontos]:
            self.dev_escolhido = prontos[0]["dev"] if prontos else None
        linhas, grupo_radio = [], None
        for s in prontos:
            linha = Adw.ActionRow(title=s["titulo"], subtitle=s["detalhe"], use_markup=False,
                                  title_lines=0, subtitle_lines=0)
            radio = Gtk.CheckButton(valign=Gtk.Align.CENTER, active=s["dev"] == self.dev_escolhido)
            if grupo_radio is None:
                grupo_radio = radio
            else:
                radio.set_group(grupo_radio)
            radio.connect("toggled", self._seguro(lambda b, dev=s["dev"]: b.get_active() and self._escolhe_dev(dev)))
            linha.add_prefix(radio)
            linha.set_activatable_widget(radio)
            linhas.append(linha)
        if not prontos:
            linhas.append(self._vazio(
                "drive-harddisk-solidstate-symbolic", "Nenhum SSD pronto para a verificação",
                "Primeiro conclua os passos da página Preparação.",
                botao=self._botao("Ir para a _Preparação", lambda: self._mostra_pagina("preparacao"),
                                  "suggested-action")))
        self._troca_linhas(self.grupo_escolha, linhas)
        self._atualiza_assistente()

    def _escolhe_dev(self, dev):
        self.dev_escolhido = dev
        self.estado.salvar(dispositivo=dev)
        self._atualiza_assistente()

    # ------------------------------------------------------------ preparacao
    def _pagina_preparacao(self):
        pagina = Adw.PreferencesPage()
        grupo = Adw.PreferencesGroup(
            title="Preparar o computador e o SSD",
            description="Faça os passos na ordem. Cada um é um botão; o aplicativo confere sozinho o que já está "
                        "feito. Alguns passos pedem a senha do sistema.")
        grupo.add(self._figura("rom-mode.svg"))
        pagina.add(grupo)
        self.grupo_passos = Adw.PreferencesGroup(title="Passos")
        pagina.add(self.grupo_passos)
        self.grupo_prep_devs = Adw.PreferencesGroup(
            title="SSD",
            description="O disco não pode estar em uso. Depois de preparado, ele some da lista de discos até ser "
                        "devolvido (ou até o computador reiniciar).")
        pagina.add(self.grupo_prep_devs)
        grupo = Adw.PreferencesGroup(title="Depois de tudo pronto")
        self.linha_prep_seguir = Adw.ActionRow(title="Verificar e recuperar", use_markup=False, subtitle_lines=0)
        self.botao_prep_seguir = self._botao("Ir para a _Recuperação", self._ir_para_real, "suggested-action",
                                             sensitive=False)
        self.linha_prep_seguir.add_suffix(self.botao_prep_seguir)
        grupo.add(self.linha_prep_seguir)
        pagina.add(grupo)
        return pagina

    # ------------------------------------------------------------ pos-recuperacao
    def _pagina_pos(self):
        pagina = Adw.PreferencesPage()
        grupo = Adw.PreferencesGroup(title="Depois da recuperação")
        self.rotulo_pos = rotulo(classes=("title-4",))
        grupo.add(self.rotulo_pos)
        pagina.add(grupo)
        pagina.add(self._grupo_jumper())

        grupo = Adw.PreferencesGroup(
            title="1. Corte de energia",
            description="O firmware novo só passa a valer depois de o computador ficar totalmente sem energia. "
                        "Reiniciar não basta.")
        grupo.add(self._figura("corte-energia.svg"))
        self.linha_cortou = Adw.ActionRow(title="Desligue, corte a energia por 30 segundos e ligue de novo",
                                          use_markup=False, title_lines=0, subtitle_lines=0)
        self.b_cortou = self._botao("_Já cortei a energia e liguei de novo", self._cortou, "suggested-action")
        self.linha_cortou.add_suffix(self.b_cortou)
        grupo.add(self.linha_cortou)
        pagina.add(grupo)

        grupo = Adw.PreferencesGroup(title="2. Conferir se o SSD voltou",
                                     description="Só leitura: vê como o SSD aparece agora e guarda um relatório.")
        self.linha_relatorio = Adw.ActionRow(title="Relatório do SSD", use_markup=False, title_lines=0, subtitle_lines=0)
        self.icone_relatorio = self._icone("dialog-information-symbolic", "dim-label")
        self.linha_relatorio.add_prefix(self.icone_relatorio)
        self.b_relatorio = self._botao("_Gerar relatório", self._relatorio, "suggested-action", acao=True)
        self.linha_relatorio.add_suffix(self.b_relatorio)
        grupo.add(self.linha_relatorio)
        pagina.add(grupo)

        grupo = Adw.PreferencesGroup(title="3. Saúde do disco",
                                     description="Só leitura: pede ao SSD os contadores de saúde (SMART). Pede a senha.")
        self.linha_smart = Adw.ActionRow(title="Contadores de saúde", use_markup=False, title_lines=0, subtitle_lines=0)
        self.b_smart = self._botao("_Ler a saúde do disco", self._smart, acao=True)
        self.linha_smart.add_suffix(self.b_smart)
        grupo.add(self.linha_smart)
        pagina.add(grupo)

        grupo = Adw.PreferencesGroup(
            title="4. Testar o disco inteiro e medir a velocidade",
            description="O SSD mostrar a capacidade real ainda não prova que ele é confiável. Este teste grava "
                        "dados conhecidos e lê de volta; no fim, mede a velocidade de leitura e escrita. ELE APAGA "
                        "TUDO QUE ESTIVER NO SSD. O teste continua mesmo se a janela for fechada.")
        self.escolha_f3 = Adw.ComboRow(title="Tamanho do teste", model=Gtk.StringList.new([
            "Rápido — cerca de 100 GB (alguns minutos)", "Completo — o disco inteiro (pode levar horas)"]))
        self.linha_f3 = Adw.ActionRow(title="Teste de gravação e leitura", use_markup=False, title_lines=0,
                                      subtitle_lines=0)
        self.icone_f3 = self._icone("dialog-information-symbolic", "dim-label")
        self.linha_f3.add_prefix(self.icone_f3)
        self.b_f3 = self._botao("_Testar o disco…", self._f3, "destructive-action", acao=True)
        self.linha_f3.add_suffix(self.b_f3)
        self.linha_vel = Adw.ActionRow(
            title="Só medir a velocidade",
            subtitle="Sem o teste de dados: prepara o disco em segundos e mede a leitura e a escrita "
                     "(1 a 2 minutos). Também apaga o SSD.", use_markup=False, title_lines=0, subtitle_lines=0)
        self.linha_vel.add_prefix(self._icone("power-profile-performance-symbolic", "dim-label"))
        self.b_vel = self._botao("_Medir a velocidade…", lambda: self._f3("velocidade"), acao=True)
        self.linha_vel.add_suffix(self.b_vel)
        self.visor_f3 = VisorRegistro(compacto=True, altura=200)
        self.visor_f3.set_visible(False)
        # andamento visual: as fases do teste e uma barra
        self.caixa_and_f3 = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, visible=False, margin_top=10)
        fases = Gtk.Box(spacing=6, homogeneous=True)
        self._fases_f3 = {}
        self._caixas_f3 = {}
        for chave, titulo, _peso in J.FASES_F3:
            caixa = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
            self._caixas_f3[chave] = caixa
            img = Gtk.Image(icon_name="radio-symbolic", pixel_size=28)
            caixa.append(img)
            caixa.append(Gtk.Label(label=titulo, wrap=True, justify=Gtk.Justification.CENTER, css_classes=["caption"]))
            fases.append(caixa)
            self._fases_f3[chave] = img
        self.barra_f3 = Gtk.ProgressBar(show_text=True)
        self.barra_f3.update_property([Gtk.AccessibleProperty.LABEL], ["Andamento do teste"])
        self.rotulo_and_f3 = Gtk.Label(css_classes=["dim-label"])
        for w in (fases, self.barra_f3, self.rotulo_and_f3):
            self.caixa_and_f3.append(w)
        for w in (self.escolha_f3, self.linha_f3, self.linha_vel, self.caixa_and_f3, self.visor_f3):
            grupo.add(w)
        pagina.add(grupo)

        self.grupo_vel = Adw.PreferencesGroup(
            title="Velocidade do disco",
            description="Medida no fim do teste ou pelo botão “Medir a velocidade”. Cada linha tem a sua escala; no "
                        "sequencial, o traço marca a velocidade da ficha técnica.")
        self.grafico_vel = GraficoVelocidade()
        quadro = Gtk.Frame(child=margens(self.grafico_vel, 10))
        quadro.add_css_class("card")
        self.grupo_vel.add(quadro)
        self.grupo_vel.set_visible(False)
        pagina.add(self.grupo_vel)

        grupo = Adw.PreferencesGroup(
            title="5. Nome do SSD (opcional)",
            description="Depois da recuperação o SSD aparece com o nome genérico do firmware (INNOGRIT). Escolha o "
                        "modelo do seu SSD numa lista de modelos conhecidos (ou digite) e o número de série da "
                        "etiqueta. Só o nome muda: os dados do disco não são tocados. Uma cópia do bloco atual é "
                        "guardada antes. Pede a senha.")
        self.linha_nome = Adw.ActionRow(title="Modelo e número de série", use_markup=False, title_lines=0, subtitle_lines=0)
        self.icone_nome = self._icone("dialog-information-symbolic", "dim-label")
        self.linha_nome.add_prefix(self.icone_nome)
        self.b_nome_voltar = self._botao("Voltar ao nome anterior…", self._nome_voltar, acao=True)
        self.b_nome = self._botao("_Gravar o nome…", self._nome, "suggested-action", acao=True)
        self.linha_nome.add_suffix(self.b_nome_voltar)
        self.linha_nome.add_suffix(self.b_nome)
        grupo.add(self.linha_nome)
        pagina.add(grupo)

        grupo = Adw.PreferencesGroup(
            title="6. Economia de energia (opcional)",
            description="Há relatos de que este controlador trava nos modos de economia de energia mais profundos "
                        "(APST). Desligá-los é uma precaução.")
        linha = Adw.ActionRow(title="Desligar a economia de energia profunda do SSD",
                              subtitle="Muda a inicialização do sistema; vale depois de reiniciar.",
                              use_markup=False, title_lines=0, subtitle_lines=0)
        self.b_apst = self._botao("_Desligar…", self._apst, acao=True)
        linha.add_suffix(self.b_apst)
        grupo.add(linha)
        pagina.add(grupo)

        self.grupo_pos_devs = Adw.PreferencesGroup(
            title="7. Devolver o SSD ao uso normal",
            description="Depois do corte de energia o SSD volta SOZINHO ao uso normal: não precisa fazer nada "
                        "aqui. Este botão só serve se você preparou o SSD e desistiu de gravar, sem reiniciar.")
        pagina.add(self.grupo_pos_devs)

        grupo = Adw.PreferencesGroup(
            title="Daqui em diante",
            description="Mantenha backup do que for importante: não se sabe por que o disco travou, e a causa pode "
                        "voltar. Se ele travar de novo, repita o processo; se acontecer com frequência, considere "
                        "a garantia ou a troca.")
        self.b_recomecar = self._botao("Terminei: esquecer esta recuperação", self._esquecer)
        grupo.add(self._rodape(self.b_recomecar))
        pagina.add(grupo)
        return pagina

    def _disco_pos(self):
        discos = J.discos_recuperados(self.devs)
        return discos[0] if discos else None

    def _atualiza_pos(self):
        pos = self.estado["pos"]
        fim = self.estado["gravacao_fim"]
        self.rotulo_pos.set_label(J.proximo_pos(self.estado) if fim or pos else
                                  "Use esta página depois de terminar a gravação na página Recuperação.")
        cortou = bool(pos.get("cortou"))
        self.b_cortou.set_visible(not cortou)
        self.linha_cortou.set_subtitle("Feito." if cortou else "")
        disco = self._disco_pos()
        self._pode(self.b_relatorio, cortou)
        rel = pos.get("relatorio")
        self.linha_relatorio.set_subtitle(
            "O SSD voltou: aparece com a identificação normal e a capacidade real." if rel is True else
            "O SSD ainda NÃO voltou. Repita o corte de energia com calma (desligue a chave da fonte, espere um "
            "minuto) e gere o relatório de novo." if rel is False else
            "Disponível depois do corte de energia." if not cortou else "Ainda não gerado.")
        self.icone_relatorio.set_from_icon_name("object-select-symbolic" if rel is True else
                                                "dialog-warning-symbolic" if rel is False else "dialog-information-symbolic")
        self.icone_relatorio.set_css_classes(["success"] if rel is True else ["warning"] if rel is False else ["dim-label"])
        sem_disco = "Disponível quando o SSD recuperado aparecer no Diagnóstico."
        nome = f"{disco['titulo']} ({disco['disco'] or 'sem disco'}, {J.capacidade_legivel(disco['tamanho_bytes'])})" if disco else ""
        self._pode(self.b_smart, cortou and disco is not None)
        self.linha_smart.set_subtitle((nome + (". Lido." if pos.get("smart") else "")) if disco else sem_disco)
        pode_f3 = cortou and disco is not None and bool(disco["disco"]) and not self.f3_ativo
        self._pode(self.b_f3, pode_f3)
        self._pode(self.b_vel, pode_f3)
        f3 = pos.get("f3")
        if self.f3_ativo:
            texto, icone, classe = ("Teste em andamento: acompanhe abaixo. Ele continua mesmo com a janela fechada.",
                                    "content-loading-symbolic", "accent")
        elif f3 is True:
            texto, icone, classe = "Teste concluído: nenhum dado perdido (Data LOST: 0.00 Byte).", "object-select-symbolic", "success"
        elif f3 is False:
            texto, icone, classe = ("O teste encontrou dados perdidos ou corrompidos: NÃO use este disco para dados "
                                    "importantes.", "dialog-error-symbolic", "error")
        elif disco and disco["montado"]:
            texto, icone, classe = "O disco está em uso: desmonte-o antes do teste.", "dialog-warning-symbolic", "warning"
        else:
            texto, icone, classe = (nome if disco else sem_disco), "dialog-information-symbolic", "dim-label"
        self.linha_f3.set_subtitle(texto)
        linhas_f3 = [t for t, _ in self.visor_f3.linhas]
        medidas = J.velocidades(linhas_f3)
        self.grafico_vel.definir(medidas)
        self.grupo_vel.set_visible(bool(medidas))
        prog = J.progresso_f3(linhas_f3)
        self.caixa_and_f3.set_visible(prog["fase"] is not None)
        if prog["fase"]:
            self.barra_f3.set_fraction(prog["fracao"])
            self.barra_f3.set_text(f"{100 * prog['fracao']:.0f}%")
            self.rotulo_and_f3.set_label(prog["texto"])
            ordem = [c for c, _t, _p in J.fases_f3(prog["modo"])]
            for chave, caixa in self._caixas_f3.items():
                caixa.set_visible(chave in ordem)
            atual = len(ordem) if prog["fase"] == "fim" else ordem.index(prog["fase"])
            for i, chave in enumerate(ordem):
                img = self._fases_f3[chave]
                feito = i < atual
                img.set_from_icon_name("object-select-symbolic" if feito else
                                       "content-loading-symbolic" if i == atual and self.f3_ativo else "radio-symbolic")
                img.set_css_classes(["success"] if feito else ["accent"] if i == atual else ["dim-label"])
        self.visor_f3.set_visible(self._console() and bool(self.visor_f3.linhas))
        self.icone_f3.set_from_icon_name(icone)
        self.icone_f3.set_css_classes([classe])
        self._pode(self.b_apst, cortou)
        nome_s = J.situacao_nome(disco, pos)
        self.linha_nome.set_subtitle(nome_s["texto"])
        self._pode(self.b_nome, cortou and nome_s["pode"])
        self.b_nome_voltar.set_visible(nome_s["pode_voltar"])
        self._pode(self.b_nome_voltar, nome_s["pode_voltar"])
        feito = bool(pos.get("nome"))
        self.icone_nome.set_from_icon_name("object-select-symbolic" if feito else "dialog-information-symbolic")
        self.icone_nome.set_css_classes(["success"] if feito else ["dim-label"])
        self.b_recomecar.set_visible(bool(fim or pos))

    def _cortou(self):
        def feito():
            self.estado.marca_pos("cortou")
            self._atualiza_pos()
            self._atualiza_jumper()
            self._verificar()

        if self.estado["jumper"]:
            self._pergunta("Você tirou o jumper?",
                           "Este SSD foi recuperado com o jumper do ROM mode. Com o computador desligado e fora da "
                           "tomada, o jumper precisa ser TIRADO antes do corte de energia; senão o SSD volta em ROM "
                           "mode e parece que nada funcionou.", "Tirei o jumper e cortei a energia", feito,
                           destrutivo=False)
        else:
            feito()

    # ------------------------------------------------------------ jumper do ROM mode
    def _grupo_jumper(self):
        """Faixa que orienta o jumper quando o diagnostico pede (fica escondida nos outros casos)."""
        grupo = Adw.PreferencesGroup(visible=False)
        linha = Adw.ActionRow(use_markup=False, title_lines=0, subtitle_lines=0)
        icone = Gtk.Image(icon_name="dialog-information-symbolic", pixel_size=32)
        linha.add_prefix(icone)
        linha.add_suffix(self._botao("Como fazer o _jumper…", self._mostra_jumper, "suggested-action"))
        grupo.add(linha)
        self._jumpers.append((grupo, linha, icone))
        return grupo

    def _atualiza_jumper(self):
        g = J.gatilho_jumper(self.devs, self.estado) if self._diag_visto else None
        icone, classe = ICONES_ESTADO[g["nivel"]] if g else ICONES_ESTADO["info"]
        for grupo, linha, img in self._jumpers:
            grupo.set_visible(g is not None)
            if g:
                linha.set_title(g["titulo"])
                linha.set_subtitle(g["texto"])
                img.set_from_icon_name(icone)
                img.set_css_classes([classe])

    def _mostra_jumper(self):
        d = Adw.AlertDialog(heading="Jumper do ROM mode",
                            body="Força o SSD a subir no modo de recuperação quando o firmware dele trava ao ligar.")
        caixa = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        caixa.append(self._figura("jumper.svg", 200))
        for n, passo in enumerate(J.JUMPER_PASSOS, 1):
            caixa.append(rotulo(f"{n}. {passo}"))
        caixa.append(rotulo("Atenção: " + J.JUMPER_RISCO, classes=("warning",)))
        d.set_extra_child(caixa)
        d.add_response("tutorial", "Ver no tutorial")
        d.add_response("ok", "Entendi")
        d.set_default_response("ok")
        d.set_close_response("ok")
        d.choose(self, None, self._seguro(
            lambda dlg, res: dlg.choose_finish(res) == "tutorial" and self._abre_tutorial("jumper")))

    # ------------------------------------------------------------ tutorial guiado
    def _pagina_tutorial(self):
        caixa = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        topo = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self.rotulo_tut_prog = rotulo(classes=("dim-label", "caption"))
        self.barra_tut = Gtk.ProgressBar()
        topo.append(self.rotulo_tut_prog)
        topo.append(self.barra_tut)
        caixa.append(margens(topo, 12))
        self.pilha_tut = Gtk.Stack(vexpand=True, transition_type=Gtk.StackTransitionType.SLIDE_LEFT_RIGHT)
        self._tut_escolhas, self._tut_checks = {}, []
        marcados = set(self.estado["tutorial"])
        for passo in J.TUTORIAL_PASSOS:
            self.pilha_tut.add_named(self._passo_tutorial(passo, marcados), passo["id"])
        caixa.append(self.pilha_tut)
        caixa.append(Gtk.Separator())
        self.b_tut_ant = self._botao("← _Anterior", lambda: self._tut_anda(0))
        self.b_tut_prox = self._botao("_Próximo →", lambda: self._tut_anda(1), "suggested-action")
        self.rotulo_tut_onde = rotulo(classes=("dim-label",), hexpand=True, justify=Gtk.Justification.CENTER)
        self.rotulo_tut_onde.set_xalign(0.5)
        nav = Gtk.Box(spacing=12)
        for w in (self.b_tut_ant, self.rotulo_tut_onde, self.b_tut_prox):
            nav.append(w)
        caixa.append(margens(nav, 10))
        self._tut_vai(J.TUTORIAL_SEQUENCIA[0])
        return caixa

    def _passo_tutorial(self, passo, marcados):
        pagina = Adw.PreferencesPage()
        grupo = Adw.PreferencesGroup(title=passo["titulo"], description=passo["texto"])
        if passo.get("figura"):
            grupo.add(self._figura(passo["figura"], 190))
        pagina.add(grupo)
        if passo.get("escolhas"):
            grupo = Adw.PreferencesGroup(title="Qual é o seu caso?")
            for texto, destino in passo["escolhas"]:
                linha = Adw.ActionRow(title=texto, use_markup=False, activatable=True, title_lines=0)
                linha.add_suffix(Gtk.Image(icon_name="go-next-symbolic"))
                linha.connect("activated", self._seguro(lambda _l, d=destino: self._tut_vai(d)))
                self._tut_escolhas[destino] = linha
                grupo.add(linha)
            pagina.add(grupo)
        if passo.get("itens"):
            grupo = Adw.PreferencesGroup(title="Marque o que já fez")
            for id_, texto in passo["itens"]:
                linha = Adw.ActionRow(title=texto, use_markup=False, title_lines=0)
                check = Gtk.CheckButton(valign=Gtk.Align.CENTER, active=id_ in marcados)
                check.connect("toggled", self._seguro(lambda b, i=id_: self._tut_marca(i, b.get_active())))
                linha.add_prefix(check)
                linha.set_activatable_widget(check)
                grupo.add(linha)
            pagina.add(grupo)
        if passo.get("ir"):
            nome, texto = passo["ir"]
            grupo = Adw.PreferencesGroup()
            grupo.add(self._rodape(self._botao(texto, lambda n=nome: self._mostra_pagina(n), "pill")))
            pagina.add(grupo)
        return pagina

    def _tut_marca(self, id_, ativo):
        marcados = [i for i in self.estado["tutorial"] if i != id_] + ([id_] if ativo else [])
        self.estado.salvar(tutorial=marcados)
        self._atualiza_tutorial()

    def _tut_vai(self, id_):
        if J.passo_tutorial(id_) is None:
            return
        self.pilha_tut.set_visible_child_name(id_)
        self._atualiza_tutorial()

    def _tut_anda(self, para_frente):
        ant, prox = J.tutorial_vizinhos(self.pilha_tut.get_visible_child_name())
        alvo = prox if para_frente else ant
        if alvo:
            self._tut_vai(alvo)

    def _abre_tutorial(self, passo=None):
        self._mostra_pagina("tutorial")
        if passo:
            self._tut_vai(passo)

    def _atualiza_tutorial(self):
        if not hasattr(self, "pilha_tut"):
            return
        atual = self.pilha_tut.get_visible_child_name()
        ant, prox = J.tutorial_vizinhos(atual)
        self.b_tut_ant.set_sensitive(ant is not None)
        self.b_tut_prox.set_sensitive(prox is not None)
        passo = J.passo_tutorial(atual)
        if passo.get("ramo"):
            self.rotulo_tut_onde.set_label(f"Caso especial: {passo['titulo']}")
        else:
            n = J.TUTORIAL_SEQUENCIA.index(atual) + 1
            self.rotulo_tut_onde.set_label(f"Passo {n} de {len(J.TUTORIAL_SEQUENCIA)}: {passo['titulo']}")
        feitos, total = J.tutorial_progresso(self.estado["tutorial"])
        self.barra_tut.set_fraction(feitos / total if total else 0)
        self.rotulo_tut_prog.set_label(f"{feitos} de {total} itens marcados (fica salvo)")
        caso = J.tutorial_caso(self.devs) if self._diag_visto else None
        destino_caso = {"rom": "preparar"}.get(caso, caso)
        for destino, linha in self._tut_escolhas.items():
            if destino == destino_caso:
                linha.set_subtitle("É o que o Diagnóstico mostra agora.")
                linha.add_css_class("accent")
            else:
                linha.set_subtitle("")
                linha.remove_css_class("accent")

    def _esquecer(self):
        self._pergunta("Esquecer esta recuperação?",
                       "O aplicativo deixa de abrir nesta página. Nada muda no SSD.", "Esquecer",
                       lambda: (self.estado.recomecar(), self._atualiza_pos()), destrutivo=False)

    def _mostra_texto(self, r):
        """Poe no painel de acoes o texto que a acao devolveu (relatorio, SMART)."""
        texto = r["dados"].get("texto")
        if isinstance(texto, str) and texto.strip():
            self.visor_acao.acrescentar([(l, J.classifica(l)) for l in texto.splitlines()])
            self._mostra_visor_acao()

    def _relatorio(self):
        def fim(r):
            self._mostra_texto(r)
            if r["ok"]:
                sucesso = bool(r["dados"].get("sucesso"))
                self.estado.marca_pos("relatorio", sucesso)
                self.texto_acao.set_label("O SSD voltou com a capacidade real. O relatório ficou guardado em Registros."
                                          if sucesso else
                                          "O SSD ainda não aparece recuperado. Repita o corte de energia com calma e "
                                          "gere o relatório de novo.")
            self._atualiza_pos()

        self._acao("Gerar o relatório do SSD", lambda: J.comando_usuario("relatorio-pos"), ao_fim=fim, timeout=300)

    def _smart(self):
        disco = self._disco_pos()
        if not disco:
            return

        def fim(r):
            self._mostra_texto(r)
            if r["ok"]:
                self.estado.marca_pos("smart")
            self._atualiza_pos()

        self._acao("Ler a saúde do disco", lambda: J.comando_root("smart", dev=disco["dev"]), senha=True,
                   ao_fim=fim, timeout=900, matar=False)

    def _nome(self):
        disco = self._disco_pos()
        if not disco:
            return
        textos = oem.ler_textos_mpinfo(caminhos.FW_ROOT)
        sugerido = nomes_conhecidos.sugestao(textos[0] if textos else None, disco.get("tamanho_bytes"))

        def gravar(nome):
            def fim(r):
                if r["ok"] and r["dados"].get("mudou") is not False:
                    self.estado.marca_pos("nome")
                    self.estado.marca_pos("nome_gravado", [r["dados"].get("modelo"), r["dados"].get("serie")])
                self._atualiza_pos()
            self._acao("Gravar o nome do SSD", lambda: J.comando_root("nome", dev=disco["dev"], nome=nome),
                       senha=True, ao_fim=fim, repetir=False, timeout=300, matar=False)

        self._pede_nome(sugerido, gravar)

    def _combo_modelos(self, modelo, serie, dica, sugerido=None):
        """Lista de modelos conhecidos (tools/nomes_conhecidos.py). Escolher um preenche o campo do
        modelo e mostra o formato do numero de serie. A ultima opcao e digitar outro."""
        entradas = nomes_conhecidos.lista() + nomes_conhecidos.ssds_deste_computador()
        combo = Adw.ComboRow(title="Modelo conhecido", subtitle="Escolha o seu SSD, ou digite abaixo",
                             model=Gtk.StringList.new([nomes_conhecidos.rotulo(e) for e in entradas] +
                                                      ["Outro: digitar o modelo"]))

        def escolheu(*_):
            i = combo.get_selected()
            e = entradas[i] if i < len(entradas) else None
            if e:
                modelo.set_text(e["modelo"])
                partes = [f"Número de série: {e['formato_serie']}"] if e.get("formato_serie") else []
                if e.get("local"):
                    partes.append("Modelo copiado de um SSD instalado neste computador.")
                partes.append("Use o número da etiqueta do SSD; não copie o de outro disco.")
                if e.get("confianca") != "confirmado":
                    partes.append("Modelo ainda não confirmado num SSD de verdade.")
                dica.set_label(" ".join(partes))
                serie.set_title(f"Número de série (ex.: {e['exemplo_serie']})" if e.get("exemplo_serie")
                                else "Número de série (até 20 caracteres)")
            else:
                dica.set_label("Digite o modelo exatamente como o SSD aparecia antes (no CrystalDiskInfo, por "
                               "exemplo) e o número de série da etiqueta.")
                serie.set_title("Número de série (até 20 caracteres)")
        combo.connect("notify::selected", self._seguro(escolheu))
        combo.set_selected(entradas.index(sugerido) if sugerido in entradas else len(entradas))
        escolheu()
        return combo

    def _pede_nome(self, sugerido, ao_ok):
        """Dialogo com o modelo e o numero de serie (preenchidos com o de fabrica, se houver)."""
        d = Adw.AlertDialog(
            heading="Nome do SSD",
            body="Escolha o modelo do seu SSD e digite o número de série da etiqueta. Só o nome muda: os dados não "
                 "são tocados, e uma cópia do bloco atual fica guardada para voltar atrás.")
        d.add_response("voltar", "Voltar")
        d.add_response("sim", "Gravar o nome")
        d.set_response_appearance("sim", Adw.ResponseAppearance.SUGGESTED)
        d.set_default_response("voltar")
        d.set_close_response("voltar")
        caixa = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        lista = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        lista.add_css_class("boxed-list")
        modelo = Adw.EntryRow(title="Modelo (até 40 caracteres)")
        serie = Adw.EntryRow(title="Número de série (até 20 caracteres)")
        aviso = rotulo(classes=("caption", "error"))
        dica = rotulo(classes=("caption", "dim-label"))
        lista.append(self._combo_modelos(modelo, serie, dica, sugerido))
        lista.append(modelo)
        lista.append(serie)
        caixa.append(lista)
        caixa.append(dica)
        caixa.append(aviso)

        def confere(*_):
            erro = J.erro_do_nome(modelo.get_text(), serie.get_text())
            aviso.set_label(erro)
            aviso.set_visible(bool(erro))
            d.set_response_enabled("sim", not erro)

        for e in (modelo, serie):
            e.connect("changed", self._seguro(confere))
        confere()
        d.set_extra_child(caixa)

        def respondeu(dlg, res):
            if dlg.choose_finish(res) == "sim":
                nome = J.nome_digitado(modelo.get_text(), serie.get_text())
                if nome:
                    ao_ok(nome)
        d.choose(self, None, self._seguro(respondeu))

    def _nome_voltar(self):
        disco = self._disco_pos()
        if not disco:
            return

        def fim(r):
            if r["ok"]:
                self.estado.marca_pos("nome", False)
            self._atualiza_pos()

        self._pergunta(
            "Voltar ao nome anterior?",
            "O SSD volta a se apresentar com o nome que tinha antes da troca (a cópia guardada). Os dados não são "
            "tocados.",
            "Voltar",
            lambda: self._acao("Voltar ao nome anterior",
                               lambda: J.comando_root("nome", dev=disco["dev"], voltar=True),
                               senha=True, ao_fim=fim, repetir=False, timeout=300, matar=False),
            destrutivo=False)

    def _apst(self):
        self._pergunta("Desligar a economia de energia profunda?",
                       "Isto muda a configuração de inicialização do sistema (uma cópia da configuração atual é "
                       "guardada antes). A mudança é permanente e passa a valer depois de reiniciar o computador. "
                       "Vale para todos os SSDs NVMe do computador e pode aumentar um pouco o consumo de energia.",
                       "Desligar", lambda: self._acao("Desligar a economia de energia profunda",
                                                      lambda: J.comando_root("apst"), senha=True, repetir=False,
                                                      timeout=900, matar=False),
                       destrutivo=False)

    def _f3(self, modo=None):
        disco = self._disco_pos()
        if not disco or not disco["disco"]:
            return
        if disco["montado"]:
            self._erro("O disco está em uso", "Desmonte o disco no gerenciador de arquivos e tente de novo.")
            return
        modo = modo or J.MODOS_F3[self.escolha_f3.get_selected()]
        so_vel = modo == "velocidade"

        def lancado(r):
            self.f3_ativo = True
            if not so_vel:  # medir a velocidade nao apaga o resultado do teste de dados
                self.estado.marca_pos("f3", None)
            self.visor_f3.limpar()
            self._abre_cauda(r["dados"].get("f3_log"))
            self._atualiza_pos()

        self._pergunta(
            f"Apagar o disco {disco['disco']} e {'medir a velocidade' if so_vel else 'testar'}?",
            f"TUDO o que estiver no disco {disco['disco']} ({disco['titulo']}, "
            f"{J.capacidade_legivel(disco['tamanho_bytes'])}) será APAGADO. Não há como desfazer.\n\n"
            f"Confira se este é mesmo o SSD recuperado e não outro disco. Para confirmar, digite o nome do disco: "
            f"{disco['disco']}",
            "Apagar e medir" if so_vel else "Apagar e testar",
            lambda: self._acao("Medir a velocidade do disco" if so_vel else "Iniciar o teste do disco",
                               lambda: J.comando_root("f3", dev=disco["dev"], modo=modo, confirmar=disco["disco"]),
                               senha=True, ao_ok=lancado, repetir=False, timeout=900, matar=False),
            digitar=disco["disco"])

    def _abre_cauda(self, caminho):
        """Passa a acompanhar o registro do teste (so se ele estiver na pasta de registros)."""
        real = J.log_permitido(caminho)
        if real is None:
            return
        if self.cauda_f3 is None or self.cauda_f3.caminho != real:
            self.cauda_f3 = J.Cauda(real)
            self.visor_f3.limpar()
        self.visor_f3.set_visible(self._console())

    def _consulta_f3(self):
        """Pergunta (sem senha) se ha um teste do disco rodando; a resposta chega por idle."""
        def trabalho():
            try:
                r = J.rodar_acao(J.comando_root("estado"), timeout=30)
            except Exception:
                return
            GLib.idle_add(self._seguro(self._estado_f3), r)

        threading.Thread(target=trabalho, name="estado-f3", daemon=True).start()

    def _estado_f3(self, r):
        if not r.get("ok"):
            return False
        dados = r["dados"]
        ativo = bool(dados.get("f3_ativo"))
        self._abre_cauda(dados.get("f3_log"))
        if ativo != self.f3_ativo:
            self.f3_ativo = ativo
            self._le_f3(final=not ativo)
            self._atualiza_pos()
        return False

    def _le_f3(self, final=False):
        if self.cauda_f3 is None:
            return
        novas = self.cauda_f3.ler()
        if novas:
            self.visor_f3.acrescentar([(l, J.classifica_f3(l)) for l in novas])
            self._atualiza_pos()
        if final:
            resultado = J.resultado_f3([t for t, _ in self.visor_f3.linhas])
            if resultado is not None and self.estado["pos"].get("f3") is None and self.estado["pos"].get("cortou"):
                self.estado.marca_pos("f3", resultado)

    def _segue_f3(self):
        """A cada 3 s: le o que o teste escreveu e, de vez em quando, pergunta se ele terminou."""
        self._le_f3()
        self._f3_conta += 1
        if self.f3_ativo and self._f3_conta % 3 == 0:
            self._consulta_f3()
        return True

    # ------------------------------------------------------------ recuperacao (assistente)
    def _pagina_recuperacao(self):
        caixa = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.rotulo_conexao = rotulo(classes=("caption",))
        self.icone_conexao = Gtk.Image(icon_name="network-offline-symbolic")
        linha = Gtk.Box(spacing=8)
        linha.append(self.icone_conexao)
        linha.append(self.rotulo_conexao)
        margens(linha, 8)
        caixa.append(linha)
        caixa.append(Gtk.Separator())
        self.pilha_fluxo = Gtk.Stack(vexpand=True, transition_type=Gtk.StackTransitionType.SLIDE_LEFT_RIGHT)
        self.pilha_fluxo.add_named(self._tela_inicio(), "inicio")
        self.pilha_fluxo.add_named(self._tela_simulacao(), "simulacao")
        self.pilha_fluxo.add_named(self._tela_dispositivo(), "dispositivo")
        self.pilha_fluxo.add_named(self._tela_avisos(), "avisos")
        self.pilha_fluxo.add_named(self._tela_fluxo(), "fluxo")
        caixa.append(self.pilha_fluxo)
        return caixa

    def _vai(self, tela):
        self.tela = tela
        self._atualiza_fluxo()
        if self.tela == "avisos":
            self.entrada_pronto.set_text("")
            self.entrada_pronto.grab_focus()

    def _ir_para_real(self):
        self._mostra_pagina("recuperacao")
        if self.modelo.ola is None:
            self._vai("dispositivo")

    def _tela_inicio(self):
        pagina = Adw.StatusPage(
            title="Recuperar o SSD",
            description="O assistente leva você por três passos: verificar (só leitura), confirmar e gravar. "
                        "Um programa separado, o executor, faz o trabalho e segura o SSD; esta janela acompanha, "
                        "mostra o registro em tempo real e faz as perguntas.")
        caixa = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)
        caixa.append(self._figura("etapas.svg"))
        caixa.append(self._rodape(
            self._botao("_Simulação (treino, sem SSD)", lambda: self._vai("simulacao"),
                        tooltip_text="Conheça as telas e as confirmações sem tocar em nenhum disco"),
            self._botao("_Recuperar meu SSD", lambda: self._vai("dispositivo"), "suggested-action")))
        pagina.set_child(caixa)
        return pagina

    def _tela_simulacao(self):
        pagina = Adw.PreferencesPage()
        grupo = Adw.PreferencesGroup(title="Simulação",
                                     description="O mesmo processo contra um SSD de mentira, sem senha: nenhum "
                                                 "disco é aberto. Uma faixa amarela avisa que é simulação o tempo "
                                                 "todo. Ao fechar a janela, a simulação é encerrada.")
        self.escolha_modo = Adw.ComboRow(title="O que simular", model=Gtk.StringList.new([
            "Recuperação completa", "Só a verificação (leitura)"]))
        self.cenarios = J.cenarios()
        self.escolha_cenario = Adw.ComboRow(title="Situação", model=Gtk.StringList.new(
            [f"{n} — {d}" if d else n for n, d in self.cenarios]))
        self.escolha_escala = Adw.SpinRow(title="Velocidade (escala do tempo)",
                                          subtitle="1 = tempo real; 0,05 = vinte vezes mais rápido",
                                          adjustment=Gtk.Adjustment(value=J.ESCALA_PADRAO, lower=J.ESCALA_MIN,
                                                                    upper=J.ESCALA_MAX, step_increment=0.01,
                                                                    page_increment=0.1),
                                          digits=2)
        for w in (self.escolha_modo, self.escolha_cenario, self.escolha_escala):
            grupo.add(w)
        pagina.add(grupo)
        grupo = Adw.PreferencesGroup()
        self.botao_simular = self._botao("_Iniciar simulação", self._simular, "suggested-action", acao=True)
        grupo.add(self._rodape(self._botao("Vo_ltar", lambda: self._vai("inicio")), self.botao_simular))
        pagina.add(grupo)
        return pagina

    def _tela_dispositivo(self):
        pagina = Adw.PreferencesPage()
        pagina.add(Adw.PreferencesGroup(description=J.texto_do_que_vem()))
        pagina.add(self._grupo_jumper())
        self.grupo_escolha = Adw.PreferencesGroup(
            title="Passo 1 de 3 — Qual SSD?",
            description="Aparecem aqui só os SSDs já preparados na página Preparação.")
        pagina.add(self.grupo_escolha)
        grupo = Adw.PreferencesGroup(
            title="Passo 2 de 3 — Verificar (só leitura)",
            description="Confere os arquivos de firmware e lê a identidade do SSD. Nada é gravado. Pede a senha.")
        self.linha_check = Adw.ActionRow(title="Verificação", use_markup=False, subtitle_lines=0)
        self.icone_check = Gtk.Image(icon_name="dialog-information-symbolic", pixel_size=28)
        self.linha_check.add_prefix(self.icone_check)
        self.botao_check = self._botao("_Verificar", self._lancar_check, "suggested-action", acao=True)
        self.linha_check.add_suffix(self.botao_check)
        grupo.add(self.linha_check)
        pagina.add(grupo)
        grupo = Adw.PreferencesGroup(
            title="Passo 3 de 3 — Recuperar",
            description="Só fica disponível depois de uma verificação bem-sucedida deste mesmo SSD, feita agora, "
                        "com o aplicativo aberto. Antes de gravar, uma tela mostra os avisos e pede uma confirmação.")
        self.botao_recuperar = self._botao("_Recuperar…", lambda: self._vai("avisos"), "destructive-action",
                                           acao=True, sensitive=False)
        linha = Adw.ActionRow(title="Gravar o firmware", subtitle="Apaga todos os dados do SSD.", use_markup=False)
        linha.add_suffix(self.botao_recuperar)
        grupo.add(linha)
        pagina.add(grupo)
        grupo = Adw.PreferencesGroup()
        grupo.add(self._rodape(self._botao("Vo_ltar", lambda: self._vai("inicio"))))
        pagina.add(grupo)
        return pagina

    def _tela_avisos(self):
        pagina = Adw.PreferencesPage()
        self.grupo_avisos = Adw.PreferencesGroup(title="Antes de gravar, leia")
        self.linha_alvo = Adw.ActionRow(title="SSD que será apagado e regravado", use_markup=False, title_lines=0,
                                        subtitle_lines=0)
        self.linha_alvo.add_prefix(self._icone("drive-harddisk-solidstate-symbolic", "error", 32))
        self.grupo_avisos.add(self.linha_alvo)
        self.grupo_avisos.add(self._figura("nao-feche.svg"))
        for i, texto in enumerate(J.AVISOS_RUN):
            linha = Adw.ActionRow(title=texto, use_markup=False, title_lines=0)
            linha.add_prefix(self._icone("dialog-warning-symbolic" if i == 0 else "emblem-important-symbolic",
                                         "error" if i == 0 else "warning", 24))
            self.grupo_avisos.add(linha)
        pagina.add(self.grupo_avisos)

        grupo = Adw.PreferencesGroup(
            title="Nome do SSD depois da recuperação",
            description="Opcional: o firmware novo se apresenta como “INNOGRIT”. Escolha aqui o modelo do seu SSD e "
                        "digite o número de série da etiqueta para ele já sair com o nome certo. Também dá para fazer "
                        "isso depois, na Pós-recuperação.")
        self.troca_nome_run = Adw.SwitchRow(title="Gravar o modelo e o número de série",
                                            subtitle="Desligado: fica o nome genérico (INNOGRIT).")
        self.modelo_run = Adw.EntryRow(title="Modelo (até 40 caracteres)", visible=False)
        self.serie_run = Adw.EntryRow(title="Número de série (até 20 caracteres)", visible=False)
        self.dica_nome_run = rotulo(classes=("caption", "dim-label"), visible=False)
        textos = oem.ler_textos_mpinfo(caminhos.FW_ROOT)  # de uma gravacao anterior, se houver
        self.combo_run = self._combo_modelos(self.modelo_run, self.serie_run, self.dica_nome_run,
                                             nomes_conhecidos.sugestao(textos[0]) if textos else None)
        self.combo_run.set_visible(False)
        self.aviso_nome_run = rotulo(classes=("caption", "error"), visible=False)
        self.troca_nome_run.connect("notify::active", self._seguro(lambda *_: self._atualiza_nome_run()))
        for e in (self.modelo_run, self.serie_run):
            e.connect("changed", self._seguro(lambda *_: self._atualiza_nome_run()))
        for w in (self.troca_nome_run, self.combo_run, self.modelo_run, self.serie_run, self.dica_nome_run,
                  self.aviso_nome_run):
            grupo.add(w)
        pagina.add(grupo)

        grupo = Adw.PreferencesGroup(
            title="Confirmação",
            description=f"Se está tudo certo, digite {J.FRASE_PRONTO} no campo abaixo. O sistema vai pedir a senha, e "
                        "durante a gravação ainda haverá duas confirmações.")
        self.entrada_pronto = Adw.EntryRow(title=f"Digite {J.FRASE_PRONTO}")
        self.entrada_pronto.connect("changed", self._seguro(lambda *_: self._atualiza_assistente()))
        self.entrada_pronto.connect("entry-activated", self._seguro(lambda *_: self._lancar_run()))
        grupo.add(self.entrada_pronto)
        self.botao_run = self._botao("_Iniciar a recuperação", self._lancar_run, "destructive-action", acao=True,
                                     sensitive=False)
        grupo.add(self._rodape(self._botao("Vo_ltar", lambda: self._vai("dispositivo")), self.botao_run))
        pagina.add(grupo)
        return pagina

    def _tela_fluxo(self):
        tela = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.faixa_conexao = Adw.Banner(revealed=False, title="Conexão com o executor perdida: reconectando a cada "
                                        "2 s. O executor segue sozinho; nada foi interrompido.")
        tela.append(self.faixa_conexao)
        topo = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        cabeca = Gtk.Box(spacing=12)
        self.rotulo_passo = rotulo(classes=("title-2",), hexpand=True)
        cabeca.append(self.rotulo_passo)
        self.rotulo_passo_sub = rotulo(classes=("dim-label",))
        self.barra_progresso = Gtk.ProgressBar(margin_top=6)
        self.barra_progresso.update_property([Gtk.AccessibleProperty.LABEL], ["Progresso das etapas"])
        for w in (cabeca, self.rotulo_passo_sub, self.barra_progresso):
            topo.append(w)
        tela.append(margens(topo))

        painel = Gtk.Paned(wide_handle=True, position=300, shrink_start_child=False, shrink_end_child=False,
                           vexpand=True)
        esquerda = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self.rotulo_executor = rotulo(classes=("caption", "dim-label"))
        self.lista_etapas = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        self.lista_etapas.add_css_class("boxed-list")
        self._etapas = {}
        for nome, titulo in J.ETAPAS:
            caixa = Gtk.Box(spacing=10)
            img, txt = Gtk.Image(), rotulo(titulo)
            caixa.append(img)
            caixa.append(txt)
            self.lista_etapas.append(Gtk.ListBoxRow(child=margens(caixa, 8), activatable=False))
            self._etapas[nome] = (img, txt, titulo)
        esquerda.append(self.lista_etapas)
        esquerda.append(self.rotulo_executor)
        self.rotulo_resultado = rotulo(classes=("heading",), visible=False)
        self.rotulo_volta = rotulo(classes=("caption", "dim-label"), visible=False)
        self.botao_nova = self._botao("Voltar ao início", self._voltar_ao_inicio, "suggested-action",
                                      visible=False, halign=Gtk.Align.START)
        self.botao_ir_pos = self._botao("Ir para a _Pós-recuperação", lambda: self._mostra_pagina("pos"),
                                        "suggested-action", visible=False, halign=Gtk.Align.START)
        for w in (self.rotulo_resultado, self.rotulo_volta, self.botao_ir_pos, self.botao_nova):
            esquerda.append(w)
        painel.set_start_child(Gtk.ScrolledWindow(child=margens(esquerda), hscrollbar_policy=Gtk.PolicyType.NEVER,
                                                  width_request=240))
        direita = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        direita.append(self._painel_pedido())
        self.registro = VisorRegistro()
        direita.append(self.registro)
        # com o registro recolhido, uma ilustracao do momento ocupa o lugar dele
        self.figuras_fluxo = Gtk.Stack(vexpand=True, visible=False)
        for nome in ("etapas.svg", "nao-feche.svg", "corte-energia.svg"):
            self.figuras_fluxo.add_named(self._figura(nome, 200), nome)
        direita.append(self.figuras_fluxo)
        painel.set_end_child(margens(direita))
        tela.append(painel)
        return tela

    def _painel_pedido(self):
        """Painel fixo (nao um dialogo que some) com o pedido aberto pelo executor."""
        self.painel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, visible=False)
        self.painel.add_css_class("card")
        self.painel.add_css_class("painel-pedido")
        self.p_titulo = rotulo(classes=("title-3",))
        self.p_texto = rotulo(selecionavel=True)
        self.p_figura = self._figura("corte-energia.svg", 120)
        self.p_explica = rotulo(classes=("dim-label",))
        self.p_digite = rotulo("Para continuar, digite exatamente:")
        self.p_frase = rotulo(classes=("frase",))  # nao selecionavel: e para digitar, nao para copiar
        self.p_entrada = Gtk.Entry(placeholder_text="Digite a frase aqui", hexpand=True,
                                   input_hints=Gtk.InputHints.NO_SPELLCHECK | Gtk.InputHints.NO_EMOJI)
        self.p_entrada.update_property([Gtk.AccessibleProperty.LABEL], ["Frase de confirmação"])
        self.p_entrada.connect("changed", self._seguro(lambda *_: self._atualiza_botoes()))
        self.p_entrada.connect("activate", self._seguro(lambda *_: self._continuar()))
        self.p_enviado = rotulo(classes=("caption",), visible=False)
        botoes = Gtk.Box(spacing=8)
        self.b_abortar = self._botao("_Abortar", self._abortar)
        self.b_abrir_registro = self._botao("A_brir o registro", self._abre_registro_atual, visible=False)
        self.b_continuar = self._botao("_Continuar", self._continuar, sensitive=False)
        self.b_encerrar = self._botao("_Encerrar executor", self._encerrar, "destructive-action")
        botoes.append(self.b_abortar)
        botoes.append(self.b_abrir_registro)
        botoes.append(Gtk.Box(hexpand=True))
        botoes.append(self.b_encerrar)
        botoes.append(self.b_continuar)
        for w in (self.p_titulo, self.p_texto, self.p_figura, self.p_explica, self.p_digite, self.p_frase,
                  self.p_entrada, self.p_enviado, botoes):
            self.painel.append(w)
        return self.painel

    # ---- lancamento
    def _espera_executor(self, erro_de_lancamento=None):
        """Depois de lancar um executor: nada mais pode ser lancado ate o "ola" chegar (ou 30 s)."""
        self._lancando = True
        self._trava()
        prazo = time.monotonic() + 30

        def espera():
            erro = erro_de_lancamento() if erro_de_lancamento else None
            if self.modelo.ola is None and erro is None and time.monotonic() < prazo:
                self.conexao.acordar()
                return True
            self._lancando = False
            self._trava()
            if self.modelo.ola is None and erro is not None:
                self._erro("Não foi possível iniciar", erro)
            elif self.modelo.ola is None:
                self.aviso("O executor não respondeu em 30 s; o aplicativo continua tentando conectar.")
            self._atualiza_fluxo()
            return False

        def protegido():
            try:
                return espera()
            except Exception:
                self._lancando = False
                self._trava()
                raise

        GLib.timeout_add(200, self._seguro(protegido))

    def _simular(self):
        if self.modelo.ola is not None or self._travado():
            return
        modo = ("run", "check")[self.escolha_modo.get_selected()]
        cenario = self.cenarios[self.escolha_cenario.get_selected()][0]
        try:
            proc, erros = J.lancar_simulacao(modo, cenario, self.escolha_escala.get_value())
        except (OSError, ValueError) as e:
            self._erro("Não consegui iniciar a simulação", str(e))
            return
        self._lancados.append(proc)

        def erro():
            texto = J.erro_de_lancamento(proc, erros)
            if texto is not None or self.modelo.ola is not None:
                erros.close()
            return texto

        self._espera_executor(erro)

    def _recolhe_lancados(self):
        self._lancados = [p for p in self._lancados if p.poll() is None]  # so o wait(): nada e morto
        return True

    def _lancar_check(self):
        dev = self.dev_escolhido
        if not dev or self.modelo.ola is not None or self._travado():
            return

        def lancado(r):
            self.regra.check_lancado(dev)  # so conta o check que esta janela lancou
            self._espera_executor()

        self._acao("Iniciar a verificação", lambda: J.comando_root("executor", modo="check", dev=dev),
                   senha=True, ao_ok=lancado, timeout=900, matar=False)

    def _nome_run(self):
        """(False, None): nome de fabrica; (True, (modelo, serie)): o escolhido; (True, None): invalido."""
        if not self.troca_nome_run.get_active():
            return False, None
        return True, J.nome_digitado(self.modelo_run.get_text(), self.serie_run.get_text())

    def _atualiza_nome_run(self):
        ativo = self.troca_nome_run.get_active()
        for e in (self.combo_run, self.modelo_run, self.serie_run, self.dica_nome_run):
            e.set_visible(ativo)
        erro = J.erro_do_nome(self.modelo_run.get_text(), self.serie_run.get_text()) if ativo else ""
        self.aviso_nome_run.set_label(erro)
        self.aviso_nome_run.set_visible(bool(erro))
        self._atualiza_assistente()

    def _lancar_run(self):
        dev = self.dev_escolhido
        if not (self.regra.pode(dev) and J.pronto_confere(self.entrada_pronto.get_text())):
            return
        escolheu, nome = self._nome_run()
        if escolheu and nome is None:
            return
        if self.modelo.ola is not None or self._travado():
            return

        def lancado(r):
            self.regra.run_lancado()
            self.estado.recomecar()
            self._salvou_fim = False
            self.entrada_pronto.set_text("")
            self.tela = "inicio"
            self._espera_executor()

        self._acao("Iniciar a recuperação", lambda: J.comando_root("executor", modo="run", dev=dev, nome=nome),
                   senha=True, ao_ok=lancado, repetir=False, timeout=900, matar=False)

    def _atualiza_assistente(self):
        """Estado dos botoes das telas "dispositivo" e "avisos" (a regra esta no modelo)."""
        dev = self.dev_escolhido
        livre = self.modelo.ola is None
        pode = self.regra.pode(dev)
        self._pode(self.botao_simular, livre)
        self._pode(self.botao_check, bool(dev) and livre)
        self._pode(self.botao_recuperar, pode and livre)
        self.linha_check.set_subtitle(self.regra.motivo(dev) if dev else "Escolha um SSD acima.")
        visto = self.regra.visto[1] if self.regra.visto and self.regra.visto[0] == dev else None
        icone, classe = (("object-select-symbolic", "success") if pode else
                         ("dialog-warning-symbolic", "warning") if visto in ("saudavel", "falhou", "travado") else
                         ("dialog-information-symbolic", "dim-label"))
        self.icone_check.set_from_icon_name(icone)
        self.icone_check.set_css_classes([classe])
        escolheu, nome = self._nome_run()
        self._pode(self.botao_run, pode and livre and J.pronto_confere(self.entrada_pronto.get_text())
                   and not (escolheu and nome is None))
        ident = self.regra.ident if pode else None
        if ident:
            self.linha_alvo.set_subtitle(f"Modelo “{ident[1]}”, número de série “{ident[0]}”, no endereço {dev}.\n"
                                         "É o SSD que hoje aparece com só ~2 GB (o sintoma do travamento).")
        else:
            self.linha_alvo.set_subtitle(f"Endereço {dev}." if dev else "")
        if self.tela == "avisos" and not pode:
            self.tela = "dispositivo"  # a liberacao caiu (o dispositivo mudou): volta um passo
        self.pilha_fluxo.set_visible_child_name(J.tela_recuperacao(self.modelo, self.tela))

    def _voltar_ao_inicio(self):
        """Depois do fim (ou com o executor sumido): zera a tela e volta a procurar um executor."""
        self.modelo.zerar()
        self.registro.limpar()
        self._chave_painel = None
        self.conexao.reiniciar()
        self.conexao.retomar()
        # depois de um check bem-sucedido, direto para a tela de avisos da gravacao
        self.tela = "avisos" if self.regra.pode(self.dev_escolhido) else "dispositivo" if self.regra.visto else "inicio"
        self._verificar()
        self._vai(self.tela)

    # ---- conexao: da thread para a interface
    def _avisado(self):
        """Chamado na thread da conexao: agenda UMA leitura da fila na thread da interface."""
        with self._lock_agenda:
            if self._agendado:
                return
            self._agendado = True
        GLib.idle_add(self._seguro(self._drena))

    def _drena(self):
        with self._lock_agenda:
            self._agendado = False
        linhas, mudou = [], False
        try:
            for _ in range(3000):  # um lote por vez, para a janela continuar respondendo
                try:
                    item = self.conexao.fila.get_nowait()
                except queue.Empty:
                    break
                mudou = True
                if item[0] == "estado":
                    self._estado_conexao(item[1], item[2])
                    continue
                if not self.conexao.atual(item):
                    continue  # sobra de uma conexao anterior ao ultimo reinicio
                for efeito in self.modelo.aplicar(item[1]):
                    if efeito[0] == "linhas":
                        linhas.extend(efeito[1])
                    elif efeito[0] == "reiniciar":
                        linhas = []
                        self.registro.limpar()
                        self._chave_painel = None
                        self.conexao.reiniciar()
                    elif efeito[0] == "ola":
                        self._lancando = False
                        self._mostra_pagina("recuperacao")
                    elif efeito[0] == "pedido":
                        self._gravacao_no_fim()
                    elif efeito[0] == "fim":
                        self._terminou()
            else:
                self._avisado()  # sobrou coisa na fila: outro lote
        finally:
            if linhas:
                self.registro.acrescentar(linhas)
            if mudou:
                self._trava()
                self._atualiza_fluxo()
        return False

    def _gravacao_no_fim(self):
        """O hold final de uma gravacao REAL apareceu: guarda isso ja (a energia sera cortada)."""
        m = self.modelo
        if m.fim_gravacao and not m.simulacao and not self._salvou_fim:
            self._salvou_fim = True
            self.estado.gravacao_terminou((m.ola or {}).get("dev"))
            self._atualiza_pos()

    def _terminou(self):
        m = self.modelo
        if self.regra.fim(m):
            self.estado.salvar(ultimo_check={"dev": self.regra.liberado, "quando": time.time(),
                                             "estado": self.regra.visto[1]})
        visto = self.regra.visto
        if visto and visto[1] == "travado" and not m.simulacao and J.dev_valido(visto[0]):
            self.estado.viu_travado(visto[0])
            self._atualiza_jumper()
        self._gravacao_no_fim()
        self._lista_registros()

    def _estado_conexao(self, estado, detalhe):
        self._conexao = estado
        if estado != "conectado":
            self.modelo.conexao_caiu()
        texto = J.Conexao.ESTADOS.get(estado, estado)
        if estado == "procurando":
            texto += ". Quando um for iniciado, o aplicativo conecta a ele sozinho."
        self.rotulo_conexao.set_label(texto)
        self.icone_conexao.set_from_icon_name({"conectado": "network-transmit-receive-symbolic",
                                               "reconectando": "network-error-symbolic"}.get(estado, "network-offline-symbolic"))
        self.icone_conexao.set_css_classes({"conectado": ["success"], "reconectando": ["error"]}.get(estado, ["dim-label"]))

    # ---- desenha o estado do modelo
    def _atualiza_fluxo(self):
        m = self.modelo
        self._atualiza_assistente()
        self.faixa.set_label(m.texto_simulacao())
        self.faixa.set_visible(bool(m.simulacao))
        conectado = self._conexao == "conectado"
        if m.ola is not None:
            tipo = f"simulação “{m.simulacao}”" if m.simulacao else "SSD de verdade"
            oque = "verificação" if m.modo == "check" else "recuperação"
            self.titulo.set_subtitle(f"{tipo} · {oque}")
            self.rotulo_executor.set_label(f"Executor nº {m.pid}: {oque} ({tipo}).\n"
                                           f"Registro: {os.path.basename(str(m.ola.get('log') or '—'))}")
            if conectado:
                self.rotulo_conexao.set_label(f"Conectado ao executor nº {m.pid}: {oque} ({tipo}).")
        else:
            self.titulo.set_subtitle("")
        fracao, titulo, explicacao = J.progresso(m)
        self.rotulo_passo.set_label(titulo)
        self.rotulo_passo_sub.set_label(explicacao)
        self.barra_progresso.set_fraction(fracao)
        for nome, _titulo, estado in m.estado_etapas():
            img, txt, titulo_etapa = self._etapas[nome]
            icone, classe, sufixo = ICONES_ETAPA[estado]
            img.set_from_icon_name(icone)
            img.set_css_classes([classe])
            txt.set_label(titulo_etapa + sufixo)
            txt.set_css_classes(["etapa-atual"] if estado == "atual" else ["dim-label"] if estado in ("pendente", "pulada") else [])
        # resultado e volta ao inicio
        desfecho = m.desfecho()
        if desfecho:
            self.rotulo_resultado.set_label(titulo)
            self.rotulo_resultado.set_css_classes(["heading"] + (["success"] if desfecho in DESFECHO_BOM else
                                                                 [] if desfecho in ("desistiu", "check_saudavel") else ["error"]))
            self.rotulo_volta.set_label(explicacao + (" (Era uma simulação: nada foi gravado em disco nenhum.)"
                                                      if m.simulacao else ""))
            self.botao_nova.set_label("_Continuar para a gravação" if self.regra.pode(self.dev_escolhido)
                                      else "_Nova execução")
        else:
            self.rotulo_volta.set_label("Sem conexão com o executor. Ele segue sozinho e o aplicativo reconecta "
                                        "quando ele responder. Se ele não existe mais, volte ao início.")
            self.botao_nova.set_label("Voltar ao início")
        self.rotulo_resultado.set_visible(bool(desfecho))
        sumiu = m.ola is not None and not m.terminou and not conectado
        self.faixa_conexao.set_revealed(sumiu)
        self.rotulo_volta.set_visible(bool(desfecho) or sumiu)
        self.botao_nova.set_visible(bool(desfecho) or sumiu)
        real_concluida = desfecho in ("concluida", "parcial") and not m.simulacao
        self.botao_ir_pos.set_visible(real_concluida)
        self.botao_nova.set_css_classes([] if real_concluida else ["suggested-action"])
        # registro recolhivel: no lugar dele, a ilustracao do momento
        mostra = self._console()
        self.registro.set_visible(mostra)
        hold_final = m.pedido is not None and m.pedido.get("modo") == "hold" and m.fim_gravacao
        self.figuras_fluxo.set_visible(not mostra and not hold_final)  # no hold final a figura ja esta no painel
        if hold_final or desfecho == "concluida":
            self.figuras_fluxo.set_visible_child_name("corte-energia.svg")
        elif not desfecho and m.etapa in ("loader", "programmer", "ddr_mpinfo", "confirmacao_destrutiva",
                                          "destrutiva", "finalizacao"):
            self.figuras_fluxo.set_visible_child_name("nao-feche.svg")
        else:
            self.figuras_fluxo.set_visible_child_name("etapas.svg")
        self._desenha_pedido()

    def _desenha_pedido(self):
        m = self.modelo
        p = m.pedido
        chave = m.chave_pedido()
        if chave != self._chave_painel:
            self._solta_foco()
        self.painel.set_visible(p is not None)
        if p is None:
            self._chave_painel = None
            return
        modo = p["modo"]
        if chave != self._chave_painel:  # pedido novo: o campo SEMPRE comeca vazio
            self._chave_painel = chave
            self.p_entrada.set_text("")
            self.p_texto.set_label(str(p.get("texto") or ""))
            self.p_frase.set_label(str(p.get("frase") or ""))
            for classe in ("painel-hold", "painel-destrutivo", "fim-ok"):
                self.painel.remove_css_class(classe)
            hold_final = modo == "hold" and m.fim_gravacao
            if modo == "confirmar":
                self.p_titulo.set_label("Confirmação necessária")
                self.p_explica.set_label("O processo está parado esperando esta resposta. Só a frase exata continua; "
                                         "“Desistir” encerra sem gravar nada.")
                self.b_abortar.set_label("_Desistir")
                self.b_continuar.set_css_classes(["suggested-action"])
            elif modo == "frase":
                self.painel.add_css_class("painel-destrutivo")
                self.p_titulo.set_label("Última confirmação: daqui em diante não há volta")
                self.p_explica.set_label("Leia com calma: o executor mantém o SSD ativo enquanto espera. Só a frase "
                                         "exata continua. “Abortar” não grava a parte final e deixa o executor "
                                         "segurando o SSD.")
                self.b_abortar.set_label("_Abortar")
                self.b_continuar.set_css_classes(["destructive-action"])
            elif hold_final:
                self.painel.add_css_class("painel-hold")
                self.painel.add_css_class("fim-ok")
                self.p_titulo.set_label("Gravação concluída: falta o corte de energia")
                self.p_explica.set_label("Clique em Concluir e depois desligue o computador e corte a energia, como "
                                         "na figura. Ao ligar de novo, abra este aplicativo: ele continua do ponto certo.")
                self.b_encerrar.set_label("_Concluir")
                self.b_encerrar.set_css_classes(["suggested-action"])
            else:
                self.painel.add_css_class("painel-hold")
                self.p_titulo.set_label("O executor está SEGURANDO o SSD")
                self.p_explica.set_label("Algo não saiu como esperado, e o executor mantém o SSD aberto (mesmo com "
                                         "esta janela fechada) até você encerrá-lo. Antes, leia a mensagem acima e "
                                         "abra o registro para guardar o que aconteceu.")
                self.b_encerrar.set_label("_Encerrar executor")
                self.b_encerrar.set_css_classes(["destructive-action"])
            self.p_figura.set_visible(hold_final)
            self.b_abrir_registro.set_visible(modo == "hold" and not hold_final)
            for w in (self.p_digite, self.p_frase, self.p_entrada, self.b_abortar, self.b_continuar):
                w.set_visible(modo != "hold")
            self.b_encerrar.set_visible(modo == "hold")
            if modo != "hold":
                self.p_entrada.grab_focus()
        self._atualiza_botoes()

    def _solta_foco(self):
        """Tira o foco de dentro do painel do pedido antes de esconde-lo ou desabilitar o campo."""
        foco = self.get_focus()
        if foco is not None and foco.is_ancestor(self.painel):
            self.b_console.grab_focus()

    def _atualiza_botoes(self):
        m = self.modelo
        acoes = m.acoes() if self._conexao == "conectado" else ()
        if "continuar" not in acoes:
            self._solta_foco()
        self.b_continuar.set_sensitive("continuar" in acoes and m.frase_confere(self.p_entrada.get_text()))
        self.b_abortar.set_sensitive("abortar" in acoes)
        self.b_encerrar.set_sensitive("encerrar" in acoes)
        self.p_entrada.set_sensitive("continuar" in acoes)
        p = m.pedido
        if p is not None and m.respondido == p.get("id"):
            self.p_enviado.set_label("Resposta enviada; aguardando o executor…")
        elif self._conexao != "conectado":
            self.p_enviado.set_label("Sem conexão com o executor: ele continua esperando. Os botões voltam quando reconectar.")
        elif m.incompativel:
            self.p_enviado.set_label("O executor é de outra versão do aplicativo: atualize o aplicativo para responder.")
        else:
            self.p_enviado.set_label("")
        self.p_enviado.set_visible(bool(self.p_enviado.get_label()))

    # ---- respostas
    def _envia(self, acao, texto="", chave=None):
        msg = self.modelo.resposta(acao, texto, chave=chave)
        if msg is None:
            if chave is not None:
                self.aviso("O pedido mudou enquanto a confirmação estava aberta; nada foi enviado.")
            return
        if self.conexao.enviar(msg):
            self.modelo.marcar_enviada(msg)
        else:
            self.aviso("Sem conexão com o executor; tente de novo quando reconectar.")
        self._atualiza_botoes()

    def _continuar(self):
        if self.b_continuar.get_sensitive():  # Enter no campo so vale com a frase exata
            self._envia("continuar", self.p_entrada.get_text(), self._chave_painel)

    def _abortar(self):
        p = self.modelo.pedido
        if not p:
            return
        chave = self.modelo.chave_pedido()
        if p["modo"] == "frase":
            self._pergunta("Abortar a recuperação?",
                           "A parte final NÃO será gravada, mas as duas primeiras partes do firmware já foram. O "
                           "executor passa a segurar o SSD até você encerrá-lo.",
                           "Abortar", lambda: self._envia("abortar", chave=chave))
        else:
            self._pergunta("Desistir sem gravar?",
                           "Nada é gravado no SSD e o executor termina.",
                           "Desistir", lambda: self._envia("abortar", chave=chave))

    def _encerrar(self):
        p = self.modelo.pedido
        if not p:
            return
        chave = self.modelo.chave_pedido()
        if self.modelo.fim_gravacao:
            self._pergunta("Concluir a gravação?",
                           "O executor fecha o SSD e termina. Em seguida, desligue o computador e corte a energia "
                           "(chave da fonte ou tomada) por uns 30 segundos: reiniciar não basta.",
                           "Concluir", lambda: self._envia("encerrar", chave=chave), destrutivo=False)
        else:
            self._pergunta("Encerrar o executor?",
                           "Isso FECHA o SSD: o executor deixa de segurá-lo e termina. Só faça isso depois de ler a "
                           "mensagem do executor. Se a mensagem pedir, em seguida desligue o computador e corte a "
                           "energia (chave da fonte ou tomada) por uns 30 segundos: reiniciar não basta.",
                           "Encerrar executor", lambda: self._envia("encerrar", chave=chave))

    def _abre_registro_atual(self):
        caminho = (self.modelo.ola or {}).get("log")
        self._mostra_pagina("registros")
        for a in J.listar_logs():
            if caminho and os.path.realpath(a["caminho"]) == os.path.realpath(str(caminho)):
                self._abre_registro(a)
                return
        self.aviso("O registro desta execução ainda não está na lista; ele também aparece ao vivo na Recuperação.")

    # ------------------------------------------------------------ registros
    def _pagina_registros(self):
        painel = Gtk.Paned(wide_handle=True, position=330, shrink_start_child=False, shrink_end_child=False)
        esquerda = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        topo = Gtk.Box(spacing=8)
        topo.append(rotulo("Registros guardados", classes=("heading",), hexpand=True))
        pasta = self._botao("Abrir _pasta", self._abrir_pasta, tooltip_text="Abre a pasta dos registros no gerenciador de arquivos")
        atualizar = Gtk.Button(icon_name="view-refresh-symbolic", tooltip_text="Atualizar a lista")
        atualizar.update_property([Gtk.AccessibleProperty.LABEL], ["Atualizar a lista de registros"])
        atualizar.connect("clicked", self._seguro(lambda *_: self._lista_registros()))
        topo.append(pasta)
        topo.append(atualizar)
        esquerda.append(topo)
        self.lista_logs = Gtk.ListBox(selection_mode=Gtk.SelectionMode.SINGLE)
        self.lista_logs.add_css_class("boxed-list")
        self.lista_logs.set_placeholder(self._vazio("text-x-generic-symbolic", "Nenhum registro ainda",
                                                    "Cada verificação, simulação, recuperação ou teste guarda um registro aqui."))
        self.lista_logs.connect("row-activated", self._seguro(lambda _l, linha: self._abre_registro(linha.arquivo)))
        esquerda.append(Gtk.ScrolledWindow(child=self.lista_logs, vexpand=True, hscrollbar_policy=Gtk.PolicyType.NEVER))
        painel.set_start_child(margens(esquerda))
        direita = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self.titulo_log = rotulo("Escolha um registro para abrir.", classes=("heading",))
        self.visor_log = VisorRegistro()
        direita.append(self.titulo_log)
        direita.append(self.visor_log)
        painel.set_end_child(margens(direita))
        return painel

    def _abrir_pasta(self):
        """Abre a pasta do registro escolhido; sem escolha, a primeira pasta de registros com algo."""
        linha = self.lista_logs.get_selected_row()
        if linha is not None:
            pasta = os.path.dirname(linha.arquivo["caminho"])
        else:
            pastas = J.pastas_de_logs()
            pasta = next((p for p in pastas if J.listar_logs(p)), next((p for p in pastas if os.path.isdir(p)), J.LOGS))

        def lancou(lancador, resultado):
            try:
                lancador.launch_finish(resultado)
            except GLib.Error as e:
                self._erro("Não consegui abrir a pasta", f"A pasta dos registros é: {pasta}\n\n({e.message})")

        if pasta == J.LOGS:
            try:
                os.makedirs(pasta, exist_ok=True)
            except OSError:
                pass
        Gtk.FileLauncher.new(Gio.File.new_for_path(pasta)).launch(self, None, self._seguro(lancou))

    def _lista_registros(self):
        while (linha := self.lista_logs.get_row_at_index(0)) is not None:
            self.lista_logs.remove(linha)
        for a in J.listar_logs():
            quando = time.strftime("%d/%m/%Y %H:%M:%S", time.localtime(a["mtime"]))
            linha = Adw.ActionRow(title=a["nome"], subtitle=f"{quando} · {J.tamanho_legivel(a['tamanho'])}",
                                  use_markup=False, title_lines=0, activatable=True)
            linha.add_prefix(Gtk.Image(icon_name="system-run-symbolic" if a["executor"] else "text-x-generic-symbolic"))
            linha.arquivo = a
            self.lista_logs.append(linha)

    def _abre_registro(self, arquivo):
        """Le o arquivo numa thread e poe na tela em pedacos, para a janela nao parar."""
        self._abrindo = pedido = object()
        self.titulo_log.set_label(f"Abrindo {arquivo['nome']}…")
        self.visor_log.limpar()

        def trabalho():
            try:
                partes, erro = J.ler_log_em_partes(arquivo["caminho"]), None
            except OSError as e:
                partes, erro = [], str(e)
            GLib.idle_add(self._seguro(pronto), partes, erro)

        def pronto(partes, erro):
            if self._abrindo is not pedido:
                return False  # a pessoa ja abriu outro
            if erro is not None:
                self.titulo_log.set_label("Não consegui abrir este registro.")
                self._erro("Não consegui abrir o registro", f"{arquivo['nome']}: {erro}")
                return False
            self.titulo_log.set_label(arquivo["nome"])
            fila = list(partes)

            def proxima():
                if self._abrindo is not pedido or not fila:
                    return False
                self.visor_log.acrescentar(fila.pop(0))
                return bool(fila)

            GLib.idle_add(self._seguro(proxima))
            return False

        threading.Thread(target=trabalho, name="abre-registro", daemon=True).start()

    # ------------------------------------------------------------ fechar
    def _quer_fechar(self, *_):
        m = self.modelo
        if self._pode_fechar or not (m.em_andamento() or self._ocupado or self._lancando):
            self.conexao.parar()
            return False
        if m.em_andamento() and m.simulacao:
            titulo, corpo, botao = ("Encerrar a simulação e fechar?",
                                    "A simulação em andamento será encerrada. Era só um treino: nenhum disco foi tocado.",
                                    "Encerrar e fechar")
        elif m.em_andamento():
            titulo, corpo, botao = ("Fechar a janela?",
                                    "O executor CONTINUA rodando e segurando o SSD: fechar a janela não interrompe "
                                    "nem desfaz nada. Para acompanhar ou responder de novo, abra o aplicativo outra "
                                    "vez (ele reconecta e mostra o que perdeu).", "Fechar a janela")
        else:
            titulo, corpo, botao = ("Fechar com uma ação em andamento?",
                                    "Há uma ação em andamento (esperando a senha ou trabalhando). Fechar a janela não "
                                    "a cancela: ela pode terminar sozinha, mas você não verá o resultado.",
                                    "Fechar a janela")
        d = Adw.AlertDialog(heading=titulo, body=corpo)
        d.add_response("voltar", "Voltar")
        d.add_response("fechar", botao)
        d.set_default_response("voltar")
        d.set_close_response("voltar")

        def resposta(dlg, res):
            if dlg.choose_finish(res) != "fechar":
                return
            if self.modelo.em_andamento() and self.modelo.simulacao:
                self._encerra_simulacao()
            self._pode_fechar = True
            self.close()

        d.choose(self, None, self._seguro(resposta))
        return True

    def _encerra_simulacao(self):
        """Leva a simulacao ao fim numa thread que sobrevive ao fechamento da janela (nao-daemon)."""
        pasta = self.conexao.pasta
        pid = self.modelo.pid
        proc = next((p for p in self._lancados if p.pid == pid), None)
        self.conexao.parar()
        if pasta:
            threading.Thread(target=J.encerrar_simulacao, args=(pasta, proc), name="encerra-simulacao",
                             daemon=False).start()


class Aplicacao(Adw.Application):
    """Uma instancia so: abrir de novo traz a janela que ja existe para a frente."""

    def __init__(self, pastas=None, fechar_em=None, estado=None):
        super().__init__(application_id=APP_ID)
        self.pastas, self.fechar_em, self.estado, self.janela = pastas, fechar_em, estado, None
        self.abrir_depois = None  # programa a lancar depois que esta instancia sair

    def do_activate(self):
        if self.janela is None:
            css = Gtk.CssProvider()
            css.load_from_string(CSS)
            Gtk.StyleContext.add_provider_for_display(Gdk.Display.get_default(), css,
                                                      Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
            Gtk.Window.set_default_icon_name(APP_ID)
            self.janela = Janela(self, self.pastas, self.estado)
            if self.fechar_em:
                GLib.timeout_add(int(self.fechar_em * 1000), self._fecha)
        self.janela.present()

    def _fecha(self):
        self.janela.conexao.parar()  # so a nossa ponta do socket; nenhum executor e encerrado
        self.quit()
        return False


def janela_minima(mensagem):
    """Aviso com o minimo de GTK (para um sistema antigo demais para a janela completa)."""
    print(mensagem, file=sys.stderr)
    app = Gtk.Application(application_id=APP_ID + ".Aviso")

    def ativa(a):
        w = Gtk.ApplicationWindow(application=a, title="Recuperação de SSD IG5236", default_width=520)
        w.set_child(margens(Gtk.Label(label=mensagem, wrap=True, xalign=0), 24))
        w.present()

    app.connect("activate", ativa)
    app.run([sys.argv[0]])


def main(argv=None):
    a = argparse.ArgumentParser(description="Recuperação do SSD IG5236 (não precisa de root).")
    a.add_argument("--pasta", help="pasta do socket do executor")
    a.add_argument("--fechar-em", type=float, metavar="S", help="fecha sozinha depois de S segundos (teste)")
    a = a.parse_args(argv)
    if os.geteuid() == 0:
        janela_minima("Abra este aplicativo com o seu usuário comum, não como administrador (root). "
                      "Quando for preciso, ele pede a senha.")
        return 1
    ok, mensagem = J.versoes_ok((Gtk.get_major_version(), Gtk.get_minor_version()),
                                (Adw.get_major_version(), Adw.get_minor_version()))
    if not ok:
        janela_minima(mensagem)
        return 1
    app = Aplicacao([a.pasta] if a.pasta else None, a.fechar_em)
    codigo = app.run([sys.argv[0]])
    if app.abrir_depois:  # so agora, com esta instancia encerrada (o identificador e o mesmo)
        import subprocess
        try:
            subprocess.Popen([app.abrir_depois], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, start_new_session=True, cwd="/")
        except OSError as e:
            print(f"nao consegui abrir o aplicativo instalado: {e}", file=sys.stderr)
    return codigo


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""Cliente de terminal do executor (tools/executor.py): mostra o registro e responde aos pedidos.
Pode ser fechado e aberto de novo a qualquer momento: o executor e a gravacao continuam, e ao
reconectar ele mostra o que perdeu. Nao precisa de root.

Uso:  cliente.py            (procura /run/ig5236, depois /run/user/UID/ig5236)
      cliente.py --pasta DIR
"""
import argparse, json, os, socket, sys, threading, time

ABORTAR = "ABORTAR"


def pasta_padrao():
    for p in ("/run/ig5236", f"/run/user/{os.getuid()}/ig5236"):
        if os.path.exists(os.path.join(p, "executor.sock")):
            return p
    return "/run/ig5236"


class Cliente:
    def __init__(self, pasta, saida=sys.stdout):
        self.caminho = os.path.join(pasta, "executor.sock")
        self.saida = saida
        self.ultimo = 0          # maior seq recebido: na reconexao, pede so o que vem depois
        self.pedido = None       # pedido aberto (dict)
        self.sock = None
        self.lock = threading.Lock()
        self.codigo = None

    def mostra(self, texto):
        print(texto, file=self.saida, flush=True)

    def envia(self, msg):
        with self.lock:
            if self.sock is None:
                return False
            try:
                self.sock.sendall((json.dumps(msg, ensure_ascii=False) + "\n").encode())
                return True
            except OSError:
                return False

    def trata(self, m):
        tipo = m.get("tipo")
        if "seq" in m and tipo != "ola":
            if m["seq"] <= self.ultimo:
                return
            self.ultimo = m["seq"]
        if tipo == "ola":
            sim = m.get("simulacao")
            self.mostra(f"== conectado ao executor {m.get('pid')} (modo {m.get('modo')}; log: {m.get('log')})")
            if sim:
                self.mostra(f"== SIMULACAO: cenario {sim!r}, escala {m.get('escala')}. Nenhum SSD esta sendo usado.")
        elif tipo == "log":
            self.mostra(m["texto"])
        elif tipo == "etapa":
            self.mostra(f"\n== etapa: {m['nome']}")
        elif tipo == "pedido":
            self.pedido = m
            self.mostra("\n" + "=" * 64 + "\n" + m["texto"])
            if m["modo"] == "confirmar":
                self.mostra(f"Para continuar, digite exatamente {m['frase']} (qualquer outra coisa aborta, sem gravar):")
            elif m["modo"] == "frase":
                self.mostra(f"Digite exatamente {m['frase']} para continuar, ou {ABORTAR} para desistir. "
                            "O executor mantem o keepalive enquanto isso.")
            else:
                self.mostra("O executor esta SEGURANDO o dispositivo. Enter aqui encerra o executor "
                            "(fecha o dispositivo). So faca isso depois de ler a mensagem acima.")
        elif tipo == "pedido_fechado":
            if self.pedido and self.pedido["id"] == m["id"]:
                self.pedido = None
        elif tipo == "resposta":
            self.mostra(f"(executor recebeu: {m['texto']!r})")
        elif tipo == "fim":
            self.codigo = m["codigo"]
            self.mostra(f"\n== o executor terminou o fluxo (codigo {m['codigo']})")
            self.envia({"tipo": "tchau"})

    def responde(self, linha):
        """Linha digitada. No pedido destrutivo, so manda a frase exata, ABORTAR ou Enter: um erro
        de digitacao nao vira aborto por acidente."""
        p = self.pedido
        texto = linha.strip()
        if not p:
            if texto:
                self.mostra("(nenhum pedido aberto agora)")
            return
        if p["modo"] == "frase" and texto not in ("", p["frase"], ABORTAR):
            self.mostra(f"(nao enviado: digite exatamente {p['frase']} ou {ABORTAR})")
            return
        if not self.envia({"tipo": "resposta", "id": p["id"], "texto": texto}):
            self.mostra("(sem conexao com o executor; tente de novo quando reconectar)")

    def conecta_e_le(self):
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.connect(self.caminho)
        with self.lock:
            self.sock = s
        self.envia({"tipo": "ola", "versao": 1, "desde": self.ultimo})
        try:
            for linha in s.makefile("rb"):
                try:
                    self.trata(json.loads(linha))
                except (ValueError, KeyError, TypeError):
                    continue
                if self.codigo is not None:
                    return
        finally:
            with self.lock:
                self.sock = None
            s.close()

    def roda(self):
        threading.Thread(target=self._teclado, daemon=True).start()
        while self.codigo is None:
            try:
                self.conecta_e_le()
            except OSError as e:
                self.mostra(f"(sem conexao com o executor: {e}; tentando de novo em 2 s)")
            if self.codigo is None:
                time.sleep(2)
        return self.codigo

    def _teclado(self):
        for linha in sys.stdin:
            self.responde(linha)


def main():
    a = argparse.ArgumentParser(description="Cliente de terminal do executor IG5236.")
    a.add_argument("--pasta", default=None)
    a = a.parse_args()
    try:
        return Cliente(a.pasta or pasta_padrao()).roda()
    except KeyboardInterrupt:
        print("\n(cliente fechado; o executor continua rodando. Rode este cliente de novo para voltar.)")
        return 130


if __name__ == "__main__":
    sys.exit(main())

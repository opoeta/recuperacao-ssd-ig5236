"""Onde fica cada coisa, rodando do repositorio (desenvolvimento) ou instalado pelo pacote .deb.

Instalado (/usr/lib/ig5236, tudo do root): o codigo, o upstream e, se o pacote foi gerado com ele,
o firmware ficam numa pasta que so o root altera. O que muda por usuario (firmware baixado pela
pessoa, registros da simulacao) fica na pasta da pessoa; o que o root grava (registros do executor
e do F3, a copia conferida do firmware usada na gravacao) fica em /var, numa pasta do root.

Do repositorio, tudo continua dentro dele, como antes."""
import hashlib, json, os, pwd

RAIZ = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
INSTALADO = os.path.isfile(os.path.join(RAIZ, "INSTALADO"))  # marcador posto so pelo pacote
TOOLS = os.path.join(RAIZ, "tools")
PACOTE = os.path.join(RAIZ, "firmware", "pacote-3SJ11.json")
FW_EMBUTIDO = os.path.join(RAIZ, "firmware")
UPSTREAM = os.path.join(RAIZ, "vendor", "netac-nv7000-recovery")
MANIFESTO = os.path.join(RAIZ, "vendor", "manifesto-upstream.json")
ROOT_HELPER = os.path.join(RAIZ, "ig5236-root")   # alvo do pkexec quando instalado
LOGS_ROOT = "/var/log/ig5236"
FW_ROOT = "/var/lib/ig5236/firmware"
CHAVES = ("loader", "programmer", "rdisk")
SHA_VAZIO = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"


def casa(uid=None):
    if uid is None and os.environ.get("HOME"):
        return os.environ["HOME"]
    return pwd.getpwuid(os.getuid() if uid is None else uid).pw_dir


def dados_usuario(uid=None):
    base = os.environ.get("XDG_DATA_HOME") if uid is None else None
    return os.path.join(base or os.path.join(casa(uid), ".local", "share"), "ig5236")


def estado_usuario(uid=None):
    base = os.environ.get("XDG_STATE_HOME") if uid is None else None
    return os.path.join(base or os.path.join(casa(uid), ".local", "state"), "ig5236")


def fw_usuario(uid=None):
    """Pasta onde a pessoa guarda o firmware baixado (a pasta 'pasta' do pacote fica dentro)."""
    return os.path.join(dados_usuario(uid), "firmware") if INSTALADO else FW_EMBUTIDO


def logs_usuario(uid=None):
    return os.path.join(estado_usuario(uid), "logs") if INSTALADO else os.path.join(RAIZ, "logs")


def pastas_de_logs():
    """Onde a janela procura registros (os do root e os da pessoa)."""
    return [p for p in dict.fromkeys((LOGS_ROOT, logs_usuario())) if p]


def pacote():
    with open(PACOTE, encoding="utf-8") as f:
        return json.load(f)


def le_fw(pasta, pk=None):
    """Le e confere os 3 arquivos de 'pasta'. Devolve ({chave: bytes} ou None, [relatorio]).
    Nao segue symlink no nome do arquivo e nunca le muito mais que o tamanho esperado: como root,
    esta funcao e usada para copiar o firmware da pasta da pessoa sem confiar nela."""
    pk = pk or pacote()
    dados, relatorio = {}, []
    for c in CHAVES:
        item = pk[c]
        caminho = os.path.join(pasta, pk["pasta"], item["arquivo"])
        try:
            fd = os.open(caminho, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
            with os.fdopen(fd, "rb") as f:
                b = f.read(item["tamanho_bytes"] + 1)
        except OSError:
            relatorio.append({"chave": c, "ok": False, "sha256": None, "motivo": "faltando"})
            continue
        h = hashlib.sha256(b).hexdigest()
        ok = len(b) == item["tamanho_bytes"] and h == item["sha256"].lower()
        motivo = "" if ok else ("arquivo vazio" if h == SHA_VAZIO else "conteúdo diferente do esperado")
        relatorio.append({"chave": c, "ok": ok, "sha256": h, "motivo": motivo})
        if ok:
            dados[c] = b
    return (dados if len(dados) == len(CHAVES) else None), relatorio


def fw_embutido_ok():
    try:
        return le_fw(FW_EMBUTIDO)[0] is not None
    except (OSError, ValueError, KeyError):
        return False


def fw_disponivel(uid=None):
    """Pasta com o firmware valido: o que veio no aplicativo, se veio; senao o da pessoa."""
    return FW_EMBUTIDO if fw_embutido_ok() else fw_usuario(uid)


def confere_manifesto(upstream=UPSTREAM, manifesto=MANIFESTO):
    """Upstream instalado (sem .git): todos os arquivos com o SHA-256 do manifesto, nenhum a mais.
    Devolve None se confere, ou o motivo."""
    try:
        with open(manifesto, encoding="utf-8") as f:
            m = json.load(f)
    except (OSError, ValueError):
        return "manifesto do upstream ausente ou ilegivel"
    vistos = set()
    for base, pastas, arquivos in os.walk(upstream):
        pastas[:] = [p for p in pastas if p != "__pycache__"]
        for a in arquivos:
            rel = os.path.relpath(os.path.join(base, a), upstream)
            vistos.add(rel)
            if rel not in m["arquivos"]:
                return f"arquivo a mais no upstream: {rel}"
            with open(os.path.join(upstream, rel), "rb") as f:
                if hashlib.sha256(f.read()).hexdigest() != m["arquivos"][rel]:
                    return f"arquivo alterado no upstream: {rel}"
    faltam = set(m["arquivos"]) - vistos
    return f"faltam arquivos no upstream: {sorted(faltam)[0]}" if faltam else None

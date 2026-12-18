"""Nome do SSD (modelo e numero de serie) depois da recuperacao.

O firmware generico 3.S.J.11 sobe com o nome "INNOGRIT" / "SSD-DRAM-120216-F". O nome que o
sistema ve fica no bloco de configuracao de 4 KB do firmware: lido por GetFWconfig (0xE6) e gravado
por SetFWconfig (0xE5, com o CRC32 invertido). Os lugares dos campos vem do projeto de base
(tools/recovery/oem_brand.py, recuperados do MPUtility e usados num NV7000 com o mesmo firmware):
  cfg+0x410  numero de serie (20 bytes)
  cfg+0x430  modelo (40 bytes)

O mpinfo que a recuperacao salva (cabecalho "INMW") traz dois textos: em +0x30 o nome do produto
(ex.: "Netac NV7000") e em +0x1C um codigo interno (ex.: "23073WJE40000001"). NAO sao o modelo e
o numero de serie de fabrica (um NV7000 original se apresenta como "Netac NVMe SSD 2TB", serie
"RN2023...2T......"): servem so para sugerir o modelo na lista de nomes conhecidos. O nome
gravado e sempre o que a pessoa escolhe. Nada aqui grava por conta propria: quem grava e
acoes_root.nome() (ou a etapa destrutiva, com o nome escolhido), com conferencias."""
import ctypes
import fcntl
import os
import re
import struct
import zlib

TAM = 4096
SN_OFF, SN_LEN = 0x410, 20
MODELO_OFF, MODELO_LEN = 0x430, 40
MP_MAGIC, MP_SN_OFF, MP_MODELO_OFF = b"INMW", 0x1C, 0x30
MPINFO = "mpinfo_pos_programmer.bin"  # nome do arquivo que o pipeline salva na pasta do firmware
FIRMWARE_CONFERIDO = "3.S.J.11"       # o firmware em que os lugares dos campos foram conferidos
MAGIC_GRIT, MAGIC_INNO = 0x54495247, 0x4F4E4E49
NVME_IOCTL_ADMIN_CMD = 0xC0484E41
NVME_IOCTL_RESET = 0x4E44
RE_TEXTO = re.compile(r"[\x21-\x7e](?:[\x20-\x7e]*[\x21-\x7e])?")


def campo(buf, off, n):
    """Texto de um campo de tamanho fixo (ate o primeiro NUL, sem espacos nas pontas)."""
    return bytes(buf[off:off + n]).split(b"\0")[0].decode("latin1").strip()


def texto_valido(s, n):
    return isinstance(s, str) and 0 < len(s) <= n and RE_TEXTO.fullmatch(s) is not None


def nome_valido(modelo, serie):
    """Nome escolhido pela pessoa: ASCII visivel, sem espacos nas pontas, modelo ate 40 e serie ate 20."""
    return texto_valido(modelo, MODELO_LEN) and texto_valido(serie, SN_LEN)


def campos(cfg):
    """(modelo, serie) gravados no bloco de configuracao."""
    return campo(cfg, MODELO_OFF, MODELO_LEN), campo(cfg, SN_OFF, SN_LEN)


def vazios(cfg):
    """Os dois campos estao zerados? E como a recuperacao os grava (o CONF do rdisk 3.S.J.11 vem
    com eles vazios, e o firmware entao se apresenta com o nome padrao INNOGRIT / SSD-DRAM-...)."""
    return not any(cfg[SN_OFF:SN_OFF + SN_LEN]) and not any(cfg[MODELO_OFF:MODELO_OFF + MODELO_LEN])


def aplica(cfg, modelo, serie):
    """Copia do bloco com o modelo e a serie trocados (o resto fica igual, byte a byte)."""
    if len(cfg) != TAM:
        raise ValueError("o bloco de configuração não tem 4 KB")
    if not texto_valido(modelo, MODELO_LEN) or not texto_valido(serie, SN_LEN):
        raise ValueError("modelo ou número de série inválido")
    novo = bytearray(cfg)
    for off, n, valor in ((MODELO_OFF, MODELO_LEN, modelo), (SN_OFF, SN_LEN, serie)):
        raw = valor.encode("ascii")
        novo[off:off + n] = raw + b"\0" * (n - len(raw))
    return novo


def textos_mpinfo(dados):
    """(produto, codigo) lidos do mpinfo salvo na recuperacao; None se nao der. Nao e o nome de
    fabrica: o produto so ajuda a sugerir o modelo (nomes_conhecidos.sugestao)."""
    if not isinstance(dados, (bytes, bytearray)) or len(dados) != TAM or dados[:4] != MP_MAGIC:
        return None
    codigo = campo(dados, MP_SN_OFF, MP_MODELO_OFF - MP_SN_OFF)
    produto = campo(dados, MP_MODELO_OFF, MODELO_LEN)
    if not texto_valido(produto, MODELO_LEN) or not texto_valido(codigo, SN_LEN):
        return None
    return produto, codigo


def le_arquivo(caminho):
    """Le um arquivo de exatamente 4 KB, sem seguir symlink; None se nao der."""
    try:
        fd = os.open(caminho, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError:
        return None
    try:
        dados = os.read(fd, TAM + 1)
    except OSError:
        return None
    finally:
        os.close(fd)
    return dados if len(dados) == TAM else None


def ler_textos_mpinfo(pasta):
    return textos_mpinfo(le_arquivo(os.path.join(pasta, MPINFO)))


class Nvme:
    """Comandos de administracao pelo driver nvme (/dev/nvmeN). So o root abre."""

    def __init__(self, caminho):
        self.caminho = caminho
        self.fd = os.open(caminho, os.O_RDWR | os.O_CLOEXEC)

    def fechar(self):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None

    def _admin(self, opcode, dados=None, nsid=0xFFFFFFFF, cdw10=0, cdw12=0, cdw13=0, cdw14=0, cdw15=0):
        """Devolve o status NVMe (0 = ok). 'dados' (bytearray) e o buffer de ida ou de volta."""
        cmd = bytearray(72)
        buf = (ctypes.c_char * len(dados)).from_buffer(dados) if dados is not None else None
        struct.pack_into("<BBHI", cmd, 0, opcode, 0, 0, nsid)
        struct.pack_into("<QQ", cmd, 16, 0, ctypes.addressof(buf) if buf is not None else 0)
        struct.pack_into("<II", cmd, 32, 0, len(dados) if dados is not None else 0)
        struct.pack_into("<6I", cmd, 40, cdw10, 0, cdw12, cdw13, cdw14, cdw15)
        struct.pack_into("<II", cmd, 64, 60000, 0)
        try:
            return fcntl.ioctl(self.fd, NVME_IOCTL_ADMIN_CMD, cmd, True)
        finally:
            del buf

    def ler_config(self):
        cfg = bytearray(TAM)
        st = self._admin(0xE6, cfg, cdw10=0x400, cdw12=1, cdw14=MAGIC_GRIT, cdw15=MAGIC_INNO)
        return st, cfg

    def gravar_config(self, cfg):
        dados = bytearray(cfg)
        crc = zlib.crc32(bytes(dados)) & 0xFFFFFFFF
        return self._admin(0xE5, dados, cdw10=0x400, cdw12=1, cdw14=(~crc) & 0xFFFFFFFF)

    def identidade(self):
        """(modelo, serie, firmware) lidos agora do controlador (Identify), ou None."""
        dados = bytearray(TAM)
        if self._admin(0x06, dados, nsid=0, cdw10=1) != 0:
            return None
        return campo(dados, 24, 40), campo(dados, 4, 20), campo(dados, 64, 8)

    def reiniciar(self):
        fcntl.ioctl(self.fd, NVME_IOCTL_RESET, 0)

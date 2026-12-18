"""Nomes conhecidos de SSDs com o controlador InnoGrit IG5236.

Depois da recuperacao, o firmware generico se apresenta como "INNOGRIT". Esta lista ajuda a
escolher o modelo que o SSD informava de fabrica (o texto que o CrystalDiskInfo, o `nvme list` e o
Windows mostram como "Modelo"), que costuma ser diferente do nome comercial do produto.

Cada entrada guarda so o FORMATO do numero de serie, nunca um numero real: o numero do seu SSD
esta na etiqueta dele. "confianca": "confirmado" (visto num SSD de verdade ou numa fonte que mostra
o texto exato) ou "provavel" (fonte indireta). As fontes ficam junto de cada entrada.

Pista da pesquisa: no IG5236, o começo do firmware parece indicar o fabricante (3.S = Netac,
3.2 = ADATA, 3.A = Biwin, que faz os da HP e da Acer). O pacote de recuperação deste aplicativo
(3.S.J.11, NAND YMTC) é o da Netac: para os outros, a lista serve só para o nome.
Pesquisa de 2026-12-17; sem texto confirmado: Mushkin Redline Vortex, Plextor M10P, Zhitai
TiPro7000, Neo Forza NFP455, Biwin NW200.

Para acrescentar um SSD: copie uma entrada, troque os campos e ponha a fonte."""

NOMES = [
    {
        "marca": "Netac", "produto": "NV7000", "capacidade_gb": 2000,
        "modelo": "Netac NVMe SSD 2TB",
        "formato_serie": "RN + data AAAAMMDD + 2T + 6 dígitos (18 caracteres)",
        "exemplo_serie": "RN202303072TXXXXXX",
        "firmwares": ["3.S.J.11"], "pci_vendor": "1f40", "nand": "YMTC",
        "confianca": "confirmado",
        "fontes": ["SSD do usuário (CrystalDiskInfo e PowerShell, 2026-12-17)",
                   "https://github.com/Egorich-print/netac-nv7000-recovery (STATUS.md)"],
    },
    {
        "marca": "Netac", "produto": "NV7000", "capacidade_gb": 1000,
        "modelo": "Netac NVMe SSD 1TB",
        "formato_serie": "provavelmente RN + data AAAAMMDD + 1T + 6 dígitos (deduzido do 2TB)", "exemplo_serie": None,
        "firmwares": ["3.S.F.9", "3.S.F.B", "3.S.F.C", "3.S.J.11", "3.S.J.CU", "3.S.J.JL"], "pci_vendor": "1f40", "nand": None,
        "confianca": "confirmado",
        "fontes": ["https://smarthdd.com/database/Netac-NVMe-SSD-1TB/"],
        "nota": "O mesmo texto aparece em SSDs Netac com outros controladores; os do IG5236 têm firmware 3.x.x.x.",
    },
    {
        "marca": "ADATA", "produto": "XPG Gammix S70 Blade", "capacidade_gb": 1000,
        "modelo": "XPG GAMMIX S70 BLADE",
        "formato_serie": None, "exemplo_serie": None,
        "firmwares": ["3.2.F.83", "3.2.F.74", "3.2.J.F0"], "pci_vendor": None, "nand": "Micron 176L TLC",
        "confianca": "confirmado",
        "fontes": ["https://smarthdd.com/database/XPG-GAMMIX-S70-BLADE/", "https://www.techpowerup.com/review/adata-xpg-gammix-s70-blade-2-tb/single-page.html"],
        "nota": "O modelo informado não traz a capacidade.",
    },
    {
        "marca": "ADATA", "produto": "XPG Gammix S70 Blade", "capacidade_gb": 2000,
        "modelo": "XPG GAMMIX S70 BLADE",
        "formato_serie": None, "exemplo_serie": None,
        "firmwares": ["3.2.F.83", "3.2.F.74", "3.2.J.F0"], "pci_vendor": None, "nand": "Micron 176L TLC",
        "confianca": "confirmado",
        "fontes": ["https://smarthdd.com/database/XPG-GAMMIX-S70-BLADE/3.2.J.F0"],
        "nota": "O modelo informado não traz a capacidade.",
    },
    {
        "marca": "ADATA", "produto": "XPG Gammix S70", "capacidade_gb": 1000,
        "modelo": "XPG GAMMIX S70",
        "formato_serie": None, "exemplo_serie": None,
        "firmwares": ["3.2.7.3", "3.2.9.1", "3.2.F.46"], "pci_vendor": None, "nand": "Micron 176L TLC",
        "confianca": "confirmado",
        "fontes": ["https://smarthdd.com/database/XPG-GAMMIX-S70/"],
        "nota": "O modelo informado não traz a capacidade.",
    },
    {
        "marca": "ADATA", "produto": "XPG Gammix S70", "capacidade_gb": 2000,
        "modelo": "XPG GAMMIX S70",
        "formato_serie": None, "exemplo_serie": None,
        "firmwares": ["3.2.7.3", "3.2.9.1", "3.2.F.46"], "pci_vendor": None, "nand": "Micron 176L TLC",
        "confianca": "confirmado",
        "fontes": ["https://smarthdd.com/database/XPG-GAMMIX-S70/"],
        "nota": "O modelo informado não traz a capacidade.",
    },
    {
        "marca": "HP", "produto": "FX900 Pro", "capacidade_gb": 512,
        "modelo": "HP SSD FX900 Pro 512GB",
        "formato_serie": None, "exemplo_serie": None,
        "firmwares": ["3.A.J.CR", "3.A.F.12", "3.A.F.B"], "pci_vendor": None, "nand": None,
        "confianca": "confirmado",
        "fontes": ["https://smarthdd.com/database/HP-SSD-FX900-Pro-512GB/", "https://www.tomshardware.com/reviews/hp-fx900-pro-review"],
        "nota": "Fabricado pela Biwin. O FX900 sem “Pro” usa outro controlador.",
    },
    {
        "marca": "HP", "produto": "FX900 Pro", "capacidade_gb": 1000,
        "modelo": "HP SSD FX900 Pro 1TB",
        "formato_serie": None, "exemplo_serie": None,
        "firmwares": [], "pci_vendor": None, "nand": None,
        "confianca": "provavel",
        "fontes": ["https://techpowerup.com/ssd-specs/hp-fx900-pro-2-tb.d791"],
        "nota": "Texto deduzido do 512GB (mesmo padrão com a capacidade).",
    },
    {
        "marca": "HP", "produto": "FX900 Pro", "capacidade_gb": 2000,
        "modelo": "HP SSD FX900 Pro 2TB",
        "formato_serie": None, "exemplo_serie": None,
        "firmwares": ["3.A.F.A"], "pci_vendor": None, "nand": "Micron 176L TLC",
        "confianca": "provavel",
        "fontes": ["https://www.kitguru.net/components/ssd-drives/simon-crisp/hp-fx900-pro-2tb-ssd-review/all/1"],
        "nota": "Texto deduzido do 512GB (mesmo padrão com a capacidade).",
    },
    {
        "marca": "HP", "produto": "FX900 Pro", "capacidade_gb": 4000,
        "modelo": "HP SSD FX900 Pro 4TB",
        "formato_serie": None, "exemplo_serie": None,
        "firmwares": [], "pci_vendor": None, "nand": None,
        "confianca": "provavel",
        "fontes": ["https://techpowerup.com/ssd-specs/hp-fx900-pro-2-tb.d791"],
        "nota": "Texto deduzido do 512GB (mesmo padrão com a capacidade).",
    },
    {
        "marca": "Acer", "produto": "Predator GM7000", "capacidade_gb": 1000,
        "modelo": "Predator SSD GM7000 1TB",
        "formato_serie": None, "exemplo_serie": None,
        "firmwares": [], "pci_vendor": None, "nand": None,
        "confianca": "provavel",
        "fontes": ["https://www.techpowerup.com/ssd-specs/acer-predator-gm7000-1-tb.d330"],
        "nota": "Visto como número de peça.",
    },
    {
        "marca": "Acer", "produto": "Predator GM7000", "capacidade_gb": 2000,
        "modelo": "Predator SSD GM7000 2TB",
        "formato_serie": None, "exemplo_serie": None,
        "firmwares": ["3.A.J.CR", "3.A.J.N2", "3.A.F.3"], "pci_vendor": None, "nand": None,
        "confianca": "confirmado",
        "fontes": ["https://smarthdd.com/database/Predator-SSD-GM7000-2TB/", "https://techpowerup.com/review/acer-predator-gm7000-2-tb"],
        "nota": "Fabricado pela Biwin.",
    },
    {
        "marca": "Acer", "produto": "Predator GM7000", "capacidade_gb": 4000,
        "modelo": "Predator SSD GM7000 4TB",
        "formato_serie": None, "exemplo_serie": None,
        "firmwares": ["3.A.F.12"], "pci_vendor": None, "nand": "Micron 176L TLC",
        "confianca": "confirmado",
        "fontes": ["https://www.techpowerup.com/ssd-specs/acer-predator-gm7000-4-tb.d1223", "https://techpowerup.com/review/acer-predator-gm7000-4-tb"],
        "nota": "Fabricado pela Biwin.",
    },
    {
        "marca": "Acer", "produto": "Predator GM7000HS", "capacidade_gb": 512,
        "modelo": "Predator SSD GM7000HS-512GB",
        "formato_serie": None, "exemplo_serie": None,
        "firmwares": ["3.A.J.CR"], "pci_vendor": None, "nand": None,
        "confianca": "provavel",
        "fontes": ["https://smarthdd.com/database/Predator-SSD-GM7000HS-512GB/3.A.J.CR/"],
        "nota": "Firmware igual ao do GM7000; controlador não conferido.",
    },
]


GENERICOS = ("INNOGRIT", "MN-5236")  # nomes do firmware generico e do ROM mode: nao servem de modelo


def ssds_deste_computador(sysfs="/sys"):
    """SSDs NVMe instalados aqui (so leitura, pelo sysfs; nao precisa de root), para copiar o modelo
    de um SSD igual que ainda tem o firmware original. Devolve entradas no formato de NOMES, sem o
    numero de serie (cada disco tem o seu)."""
    import os
    saida = []
    base = os.path.join(sysfs, "class", "nvme")
    try:
        ctrls = sorted(os.listdir(base))
    except OSError:
        return saida

    def le(*p):
        try:
            with open(os.path.join(base, *p)) as f:
                return f.read().strip()
        except OSError:
            return ""
    for c in ctrls:
        modelo = le(c, "model")
        if not modelo or modelo in GENERICOS:
            continue
        gb = 0
        for n in sorted(os.listdir(os.path.join(base, c))) if os.path.isdir(os.path.join(base, c)) else []:
            if n.startswith(c + "n") or (n.startswith("nvme") and "n" in n[4:]):
                tam = le(c, n, "size")
                if tam.isdigit():
                    gb = max(gb, round(int(tam) * 512 / 1e9))
        saida.append({"marca": "Neste computador", "produto": f"{c} ({le(c, 'firmware_rev') or '?'})",
                      "capacidade_gb": gb, "modelo": modelo, "formato_serie": None, "exemplo_serie": None,
                      "firmwares": [le(c, "firmware_rev")], "pci_vendor": None, "nand": None,
                      "confianca": "confirmado", "fontes": [f"/sys/class/nvme/{c}"], "local": True})
    return saida


def capacidade_legivel(gb):
    return f"{gb // 1000} TB" if gb >= 1000 and gb % 1000 == 0 else f"{gb} GB"


def rotulo(e):
    """Texto de uma entrada na lista: produto, capacidade e o modelo que ele informa."""
    if e.get("local"):
        return f"Neste computador: “{e['modelo']}” ({e['produto']})"
    return f"{e['marca']} {e['produto']} {capacidade_legivel(e['capacidade_gb'])} — “{e['modelo']}”"


def lista():
    return sorted(NOMES, key=lambda e: (e["marca"].lower(), e["produto"].lower(), e["capacidade_gb"]))


def sugestao(produto=None, tamanho_bytes=None, nomes=None):
    """A entrada que mais combina com o produto (texto do mpinfo, ex.: "Netac NV7000") e com o
    tamanho do disco; None se nada combina ou se ha empate entre capacidades."""
    candidatos = list(nomes if nomes is not None else NOMES)
    if produto:
        p = " ".join(produto.lower().split())
        candidatos = [e for e in candidatos if f"{e['marca']} {e['produto']}".lower() in p
                      or p in f"{e['marca']} {e['produto']}".lower()]
    if not candidatos:
        return None
    if isinstance(tamanho_bytes, (int, float)) and tamanho_bytes > 0:
        gb = tamanho_bytes / 1e9
        perto = [e for e in candidatos if abs(e["capacidade_gb"] - gb) <= 0.1 * e["capacidade_gb"]]
        return perto[0] if len(perto) == 1 else None
    return candidatos[0] if len(candidatos) == 1 else None

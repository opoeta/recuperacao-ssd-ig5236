# 12 — Pendrive de boot (sistema live)

Um Ubuntu mínimo que dá boot por USB e abre direto o aplicativo, já com o firmware. Serve para quem só tem Windows, ou para não mexer no sistema instalado.

> **Pronta para baixar** nos [Releases](https://github.com/opoeta/recuperacao-ssd-ig5236/releases/latest), com o firmware `3.S.J.11` (NAND YMTC) embutido. Para outra NAND, ou para conferir tudo você mesmo, gere a sua como abaixo.

## O que tem (e o que não tem)

- Ubuntu 26.04 mínimo (~1 GB), kernel 7.0, o aplicativo e as ferramentas que ele usa (`nvme-cli`, `smartmontools`, `f3`, `fio`, `parted`…).
- A tela usa o framebuffer do firmware do PC (sem drivers de vídeo) e um compositor de tela única (`cage`).
- **Não tem** área de trabalho, rede nem drivers de Wi-Fi. Nada é instalado no PC.
- Boot **UEFI** pelo shim e grub assinados do Ubuntu (testado com Secure Boot desligado) e **BIOS legado** (não testado).
- Parâmetros do kernel já prontos para o método: IOMMU ligado (`intel_iommu=on amd_iommu=on iommu=pt`), APST desligado, módulos `vfio-pci` e `iommufd` carregados no boot.

## Gerar

Num Ubuntu com o repositório e o firmware conferido em `firmware/m2_0536/`:

```bash
python3 -B -I tools/empacotar.py
sudo live/criar-iso.sh dist/ig5236-recuperacao_*_all-com-firmware.deb
```

O `criar-iso.sh` baixa os pacotes do Ubuntu (precisa de internet e de uns 5 GB livres), só escreve em `live/trabalho/` e em `dist/`, e não grava em disco nenhum. Para refazer depois de mudar o aplicativo, sem baixar tudo de novo: `sudo REAPROVEITA_BASE=1 live/criar-iso.sh …`.

## Gravar

```bash
lsblk -d -o NAME,TRAN,MODEL,SIZE                                     # ache o disco USB e o modelo
sudo live/gravar-usb.sh dist/ig5236-live_*.iso /dev/sdX "MODELO"     # APAGA o disco inteiro
```

Travas: só disco inteiro, só USB, nada dele em uso pelo sistema, e o **modelo** tem que ser o informado (evita gravar no disco errado se as letras `sdX` mudarem). No fim ele confere a gravação byte a byte. No Windows, Rufus (modo DD) ou balenaEtcher também servem.

## Usar

1. Encaixe o SSD com problema no slot M.2, ligue o PC e escolha o USB no menu de boot (F12, F11, Esc ou F8). Ative o **IOMMU/VT-d** na BIOS.
2. Escolha **"Recuperação de SSD IG5236"**. O aplicativo abre sozinho.
3. Ao fechar o aplicativo aparece um menu: reabrir, desligar, reiniciar, trocar o teclado (br/us), **salvar um diagnóstico** ou abrir um terminal.

## As partições de dados

No primeiro boot, o sistema usa o resto do USB e cria:

| Partição | Tipo | Para quê |
|---|---|---|
| `IG5236-DADOS` | ext4, 512 MiB | Registros e estado do aplicativo, mantidos entre um boot e outro |
| `RELATORIOS` | FAT32, o resto | Cópia dos registros (`registros\`), relatórios (`relatorios\`) e diagnósticos (`diagnostico\`), para **ler no Windows** |

A cópia para a `RELATORIOS` é feita a cada 20 s, ao fechar o aplicativo e ao desligar. Se o USB não tiver espaço, o sistema avisa e os registros ficam só na memória (perdem-se ao desligar).

## Se algo der errado no boot

- Escolha **"Recuperação de SSD IG5236 (diagnóstico)"** no menu: mostra as mensagens do sistema durante o boot.
- Um **diagnóstico** completo (partições, placas de vídeo e formato da tela, módulos, registro da sessão, `journalctl`, `dmesg`) é salvo em `RELATORIOS\diagnostico\` 90 s depois do boot, ao desligar e sempre que o aplicativo fecha com erro. Também pela opção 5 do menu.
- Leve o USB a qualquer PC (até Windows) e abra o arquivo mais novo dessa pasta.

## Testar numa máquina virtual

```bash
cp dist/ig5236-live_*.iso teste.img && truncate -s 4G teste.img
cp /usr/share/OVMF/OVMF_VARS_4M.fd vars.fd
qemu-system-x86_64 -enable-kvm -m 3072 -machine q35 \
  -drive if=pflash,format=raw,readonly=on,file=/usr/share/OVMF/OVMF_CODE_4M.fd -drive if=pflash,format=raw,file=vars.fd \
  -device qemu-xhci -drive if=none,id=usb,format=raw,file=teste.img -device usb-storage,drive=usb,bootindex=0
```

Na máquina virtual não há SSD InnoGrit nem IOMMU: o Diagnóstico vai dizer que falta isso, e é o esperado.

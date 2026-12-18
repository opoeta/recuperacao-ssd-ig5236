# Recuperação de SSD InnoGrit IG5236

Aplicativo gráfico (Linux, GTK 4 + libadwaita), **em português**, que traz de volta SSDs NVMe com controlador **InnoGrit IG5236** que pararam de funcionar: os que passaram a aparecer como **`MN-5236` com ~2 GB** (o *ROM mode*) e os que ficaram com o **firmware travado**. Também gera um **pendrive de boot** que abre direto o aplicativo, para quem não tem Linux instalado.

> **Origem.** Este projeto nasceu como um fork do guia [AurelioGuilherme/recuperacao-ssd-ig5236](https://github.com/AurelioGuilherme/recuperacao-ssd-ig5236) e hoje é um projeto próprio, **inspirado** nele: o guia, os scripts e a pesquisa originais continuam aqui (pasta `docs/` e `scripts/`), mas o caminho principal passou a ser o aplicativo. Veja [Créditos](#14-créditos-e-fontes).

![O aplicativo: página Início](docs/imagens/01-inicio.png)

> ## ⚠️ Leia antes de usar
> - **Todos os dados do SSD são apagados.** A recuperação devolve o disco, não os arquivos.
> - O aplicativo grava firmware **direto no controlador**. Um pacote errado pode fazer o SSD **sumir do barramento**; a volta pode exigir mexer na placa (jumper do ROM mode).
> - O firmware é da InnoGrit/Netac e vem de **sites de terceiros**, sem assinatura. O código-fonte **não** o traz; só a **ISO dos [Releases](https://github.com/opoeta/recuperacao-ssd-ig5236/releases/latest)** vem com o pacote `3.S.J.11` (NAND YMTC) embutido.
> - Testado em **poucos discos** (Netac NV7000 2 TB, NAND YMTC). Outros modelos com IG5236 **não foram testados**.
> - Se o SSD ainda está na **garantia**, use a garantia primeiro.
> - Material fornecido "como está", **por sua conta e risco**. Sem vínculo com Netac, InnoGrit ou os sites citados.

## Sumário

1. [O que é e para quem serve](#1-o-que-é-e-para-quem-serve)
2. [O aplicativo](#2-o-aplicativo)
3. [Instalar e abrir](#3-instalar-e-abrir)
4. [Pendrive de boot (sistema live)](#4-pendrive-de-boot-sistema-live)
5. [Estado de teste](#5-estado-de-teste)
6. [Outros caminhos: scripts e Windows](#6-outros-caminhos-scripts-e-windows)
7. [Estrutura do repositório](#7-estrutura-do-repositório)
8. [Pré-requisitos](#8-pré-requisitos)
9. [Arquivos de firmware (hashes)](#9-arquivos-de-firmware-hashes)
10. [Como funciona, em resumo](#10-como-funciona-em-resumo)
11. [Problemas mais comuns](#11-problemas-mais-comuns)
12. [Compatibilidade](#12-compatibilidade)
13. [Desenvolvimento e testes](#13-desenvolvimento-e-testes)
14. [Créditos e fontes](#14-créditos-e-fontes)
15. [Licença](#15-licença)

---

## 1. O que é e para quem serve

Alguns SSDs com o controlador **InnoGrit IG5236** (vendidos por Netac, ADATA, Fanxiang, Ant Esports e outras marcas) param de funcionar depois de uma falha. Há dois quadros:

| Quadro | Como aparece | O que o aplicativo faz |
|---|---|---|
| **ROM mode** | `lspci`: `[1dbe:5636]`; `nvme list`: modelo `MN-5236`, serial `SSD-5236`, **2,15 GB**; Windows: disco de ~2 GB "Não inicializado" | Grava de novo o firmware (loader → programmer → rdisk) |
| **Firmware travado** | `lspci`: `[1dbe:5236]` com o nome e a capacidade certos, mas o disco não lê nem grava, ou some | Reconhece o caso e orienta o **jumper do ROM mode** para chegar ao quadro de cima |

Antes da falha, o comum são travamentos em escrita pesada ou erro de boot (`0xc000000e`). O aplicativo **não serve** para outros controladores nem para SSDs que não aparecem de jeito nenhum.

## 2. O aplicativo

Uma janela, com uma página por etapa, que faz tudo sem terminal. Cada passo é um botão; o aplicativo mostra o que está acontecendo e pede confirmação antes de qualquer coisa sem volta. O texto técnico fica atrás do botão **Console**.

| Página | O que faz |
|---|---|
| **Início** | O que o aplicativo faz, o que você precisa e os riscos |
| **Tutorial guiado** | Passo a passo ilustrado: slot M.2, corte de energia, jumper do ROM mode, "não feche o aplicativo" |
| **Diagnóstico** | Somente leitura: confere kernel, IOMMU, VFIO, Secure Boot, programas, firmware e acha o SSD (ROM mode ou firmware travado) |
| **Preparação** | Instala dependências, obtém e confere o firmware (SHA-256), isola o SSD do driver `nvme` (VFIO) |
| **Recuperação** | Simulação e conferência somente leitura, depois a gravação com as travas de segurança; mostra cada fase |
| **Pós-recuperação** | Confere se o SSD voltou, SMART, **teste de integridade F3** (rápido ou completo), **medição de velocidade** com gráfico (fio), gravação do **nome e número de série** (com uma base de modelos conhecidos) e desligar o APST |
| **Registros** | Todos os registros guardados, com filtro, para relatar o resultado |

Por dentro: a janela roda com o seu usuário; as ações que precisam de root passam por um executor único (`ig5236-root`), chamado pelo **pkexec** com uma política polkit própria. O teste F3 roda numa unidade do systemd e continua mesmo com a janela fechada.

| Diagnóstico | Preparação |
|---|---|
| ![Diagnóstico](docs/imagens/03-diagnostico.png) | ![Preparação](docs/imagens/04-preparacao.png) |
| **Recuperação** | **Pós-recuperação** |
| ![Recuperação](docs/imagens/05-recuperacao.png) | ![Pós-recuperação](docs/imagens/06-pos.png) |

**Manual completo, com todas as telas:** [`docs/11-aplicativo.md`](docs/11-aplicativo.md).

## 3. Instalar e abrir

**Pacote pronto:** o `.deb` sem firmware está nos [Releases](https://github.com/opoeta/recuperacao-ssd-ig5236/releases/latest) (`sudo apt install ./ig5236-recuperacao_*_all.deb`); o aplicativo ensina a obter e conferir o firmware.

O aplicativo roda no Ubuntu 24.04 ou mais novo (testado também no 26.04) e em distribuições com **GTK ≥ 4.12** e **libadwaita ≥ 1.5**.

```bash
git clone https://github.com/opoeta/recuperacao-ssd-ig5236
cd recuperacao-ssd-ig5236
sudo apt install python3-gi gir1.2-gtk-4.0 gir1.2-adw-1
./scripts/linux/janela.sh          # rode SEM sudo: o aplicativo pede a senha quando precisa
```

Na página **Início**, o botão **Instalar no sistema** gera e instala um pacote `.deb` (em `/usr/lib/ig5236`, com atalho no menu). Também dá para gerar o pacote à mão:

```bash
python3 -B -I tools/empacotar.py                 # com o firmware conferido em firmware/m2_0536 (uso próprio)
python3 -B -I tools/empacotar.py --sem-firmware  # pacote que pode ser distribuído
sudo apt install ./dist/ig5236-recuperacao_*_all*.deb
```

> O pacote **com firmware** é só para uso próprio, neste computador. **Não publique** (GitHub, releases, sites). A pasta `dist/` fica fora do Git.

## 4. Pendrive de boot (sistema live)

Para quem não tem Linux: um Ubuntu mínimo (~1 GB) que dá boot por um pendrive ou disco USB e **abre direto o aplicativo**, com o firmware embutido. Não tem área de trabalho nem rede.

**Pronto para baixar:** a ISO está nos [Releases](https://github.com/opoeta/recuperacao-ssd-ig5236/releases/latest). Confira o SHA-256 e grave num pendrive ou disco USB (o disco é apagado): no Windows com o **Rufus** (modo DD) ou o **balenaEtcher**; no Linux com o `gravar-usb.sh` abaixo. O firmware embutido é o `3.S.J.11` para NAND **YMTC**: confira a NAND do seu SSD antes ([`docs/01`](docs/01-diagnostico.md)).

Para gerar a sua:

```bash
python3 -B -I tools/empacotar.py                                         # 1) pacote com firmware
sudo live/criar-iso.sh dist/ig5236-recuperacao_*_all-com-firmware.deb    # 2) ISO (precisa de internet e ~5 GB)
sudo live/gravar-usb.sh dist/ig5236-live_*.iso /dev/sdX "MODELO do disco" # 3) grava (APAGA o USB)
```

- O `gravar-usb.sh` só grava em **disco USB inteiro**, confere o **modelo** informado e confere a gravação byte a byte.
- No primeiro boot, o sistema cria no resto do USB duas partições: **`IG5236-DADOS`** (ext4, registros e estado do aplicativo, mantidos entre boots) e **`RELATORIOS`** (FAT32, cópia dos registros e relatórios para **ler no Windows**).
- Diagnóstico de boot: a entrada **"(diagnóstico)"** do menu mostra as mensagens do sistema, e um diagnóstico completo é salvo em `RELATORIOS\diagnostico` 90 s depois do boot, ao desligar e quando o aplicativo fecha com erro.

Detalhes: [`docs/12-pendrive-live.md`](docs/12-pendrive-live.md).

## 5. Estado de teste

| Item | Estado |
|---|---|
| Recuperação (método VFIO deste repositório) | ✅ **Testado** num Netac NV7000 2 TB, PN `NT01NV7000-2T0-E4X`, controlador `IG5236CAA`, NAND YMTC, pacote `3.S.J.11` |
| Ambientes | Ubuntu 24.04 (kernel 6.8, placa AMD X370) e Ubuntu 26.04 (kernel 7.0) |
| Teste de integridade (F3) | ✅ 100 GB e depois **1,70 TB** sem nenhum erro; SMART limpo |
| Aplicativo gráfico | ✅ Fluxo completo testado com o controlador simulado; diagnóstico, preparação, F3 e velocidade num disco real |
| Pendrive de boot | ✅ Boot UEFI e aplicativo testados em máquina virtual e num PC real (placa Gigabyte, GPU NVIDIA); a recuperação completa a partir dele **ainda não** |
| Windows + MPUtility | ⚠️ **Não testado por nós** (relatos de usuários em fórum) |
| Outros pacotes de firmware (Micron B47R, SK hynix), outras marcas | ❌ Não testados |

## 6. Outros caminhos: scripts e Windows

O guia original, em scripts de terminal, continua no repositório e segue válido:

| Caminho | Guia |
|---|---|
| Scripts Linux passo a passo (`scripts/linux/00` a `09`) | [`docs/03`](docs/03-linux-passo-a-passo.md) |
| Windows: MPUtility (comunidade, **não testado por nós**) | [`docs/04`](docs/04-windows-mputility.md) |
| Windows: pendrive Linux (o nosso, ou um Ubuntu Live comum) | [`docs/05`](docs/05-windows-via-linux-live.md) |

Diagnóstico somente leitura no Windows (PowerShell como Administrador, na pasta do repositório):

```powershell
Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass
.\scripts\windows\diagnostico.ps1
```

Comece por [`docs/00`](docs/00-antes-de-comecar.md) e [`docs/01`](docs/01-diagnostico.md) se quiser entender o problema antes.

## 7. Estrutura do repositório

```
recuperacao-ssd-ig5236/
├── README.md
├── LICENSE                         ← MIT (apenas para os arquivos deste repositório)
├── tools/
│   ├── janela.py                   ← o aplicativo (GTK 4 + libadwaita)
│   ├── janela_modelo.py            ← lógica da janela, sem GTK (testável)
│   ├── acoes_root.py               ← executor das ações com root (pkexec)
│   ├── acoes_usuario.py            ← ações sem root (baixar, extrair, relatórios)
│   ├── diagnostico.py              ← diagnóstico somente leitura
│   ├── guided_flash.py, executor.py← o fluxo de gravação (um único processo dono do SSD)
│   ├── simulador.py                ← controlador simulado, para testar sem hardware
│   ├── nomes_conhecidos.py, oem.py ← modelos conhecidos e nome/número de série
│   ├── empacotar.py                ← gera o pacote .deb
│   ├── verificar_firmware.py       ← confere tamanho e SHA-256 dos .fw
│   └── ilustracoes/                ← figuras do tutorial
├── live/
│   ├── criar-iso.sh                ← gera a ISO do pendrive de boot
│   ├── gravar-usb.sh               ← grava a ISO num disco USB (com travas)
│   └── raiz/                       ← arquivos do sistema live (sessão, partições do USB, diagnóstico)
├── scripts/
│   ├── linux/                      ← o caminho por scripts (00 a 09) e janela.sh (abre o aplicativo)
│   └── windows/diagnostico.ps1     ← somente leitura
├── docs/                           ← guias (00 a 12), manual do aplicativo (11), capturas e saídas reais
├── firmware/                       ← pacote-3SJ11.json (hashes); os .fw não são versionados
├── tests/                          ← testes sem hardware
├── vendor/                         ← projeto de base (MIT), baixado pelo aplicativo ou pelo script 01
└── logs/                           ← seus registros (não versionados)
```

## 8. Pré-requisitos

| Item | Detalhe |
|---|---|
| SSD | Num **slot M.2 (ou adaptador PCIe)**. **Adaptador USB-NVMe não serve** |
| Outro disco | O Linux roda de **outro disco** ou do **pendrive de boot**. O SSD a recuperar não pode estar montado |
| Linux | Kernel **≥ 6.6** (VFIO cdev + iommufd) |
| BIOS | **IOMMU ligado** (AMD-Vi/IOMMU + SVM, ou Intel VT-d) |
| Firmware | Pacote correto para a **NAND** do seu SSD ([`docs/02`](docs/02-obter-firmware.md)); o aplicativo ensina a obter e confere |
| Energia | PC na tomada, sem suspensão, ~15 minutos sem mexer |

## 9. Arquivos de firmware (hashes)

Pacote testado: `netac_3.S.J.11_external.rar` (**51 530 689 bytes**), tag `InnoGrit IG5236 MPutility v1.0.0.103 [YMTC_TAS-3.S.J.11]`.

| Arquivo | Tamanho | SHA-256 |
|---|---|---|
| `netac_3.S.J.11_external.rar` (nossa cópia) | 51 530 689 | `fc0f74f46aba91874b574f9c42d8abb7bf9c19d039e68a74a015df85d1d71b3c` |
| `loader.fw` | 20 480 | `94fde6004d6ba0b0b2d149731735b5385ee919e93a39cac14a1cf8c333bea695` |
| `programmer+cust+3SJ11+ymtcx2.fw` | 626 688 | `1946eb385805a482d4cc88e1380a952b20a2e0bd9dd7e0825a82add5f8f93894` |
| `rdisk+cust+3SJ11+512b+hcrc+semi+l0ps+iecc+semiswitch+logerr+rel+mstripe+raid+a1perf_raid+ymtcx2-cmfg.fw` | 888 832 | `8994bf34259911cf780548a896b91bc66d9a2fd3c6740fd4693b085e5d910567` |

> O site de origem **não publica hashes oficiais**. Estes são os da **cópia que testamos**. Servem para detectar download corrompido e extração falha (o SHA-256 `e3b0c442…b855` é o de um arquivo **vazio**), não para provar autenticidade.

## 10. Como funciona, em resumo

```
ROM mode  ──ToRecovery──▶  loader (20 KB)  ──▶  programmer (~610 KB)  ──▶  rdisk (~870 KB)
(MN-5236)                                        └ inicializa DDR, enxerga a NAND    └ firmware normal; ativa após corte de energia
```

Lições que custaram tentativas (detalhes em [`docs/09`](docs/09-como-funciona.md)):

1. **Não mexa no registrador `CC`** do controlador depois do commit do loader: limpar `CC.EN` reinicia o controlador e derruba o loader. O loader leva ~**80 s** para responder; espere com **um** comando pendente.
2. **Não pause** entre loader e programmer: o controlador volta ao ROM.
3. **Um único processo** segura o dispositivo; se ele termina, o dispositivo pode cair em D3cold e ficar inacessível até um corte de energia.
4. **Não use `7z`** para extrair o pacote RAR (falha com "Unsupported Method" e deixa arquivos vazios): use `unrar`.

## 11. Problemas mais comuns

| Sintoma | Primeira coisa a fazer |
|---|---|
| `BAR0 ja le 0xFFFF...` / erro ao abrir `/dev/vfio/devices/vfioN` | **Corte total de energia** e refaça a Preparação (ou o script `04`) |
| `/dev/vfio/devices/` vazio | Preparação → isolar o SSD (ou o script `04-preparar-vfio.sh`) |
| Hash diferente / arquivo vazio | Use `unrar`; refaça o download; **não prossiga** |
| Programmer falhou (`status=None`) | Corte de energia e refaça a Recuperação (ou o `06-run.sh`) |
| Continua `MN-5236` depois de tudo | O corte de energia não foi completo; repita com a fonte desligada |
| O SSD sumiu do `lspci` | **Pare.** Garantia, laboratório ou técnico |

Tabela completa: [`docs/08-solucao-de-problemas.md`](docs/08-solucao-de-problemas.md).

## 12. Compatibilidade

| Hardware | Situação |
|---|---|
| Netac NV7000 2 TB (YMTC) | ✅ Testado |
| Netac NV7000 1 TB (YMTC) | Relato de fórum com o mesmo pacote (via MPUtility) |
| NV7000 com NAND Micron B47R / SK hynix | Pacotes diferentes existem; **não testados** |
| Netac NV7000-T / -Q (Maxio MAP1602) | ❌ **Outro controlador** — este guia não serve |
| ADATA XPG, Fanxiang, Ant Esports… (IG5236) | Relatos de fórum com MPUtility; **não testado** por nós |
| Outros controladores | ❌ Não serve |

## 13. Desenvolvimento e testes

Os testes não precisam de hardware (o controlador é simulado):

```bash
python3 -B -m unittest discover tests
```

Os relatórios gerados numa máquina têm números de série e ficam fora do Git (`relatorios/`, `logs/`, `dist/`).

## 14. Créditos e fontes

- **[AurelioGuilherme/recuperacao-ssd-ig5236](https://github.com/AurelioGuilherme/recuperacao-ssd-ig5236)** — o guia em português que deu origem a este projeto. Este repositório começou como um fork dele e hoje é um projeto à parte, **inspirado** nele.
- **`Egorich-print/netac-nv7000-recovery`** (MIT) — a engenharia reversa e o driver NVMe em espaço de usuário (`netac_pipeline.py`) em que o fluxo de gravação se apoia. Sem ele, nada disto existiria.
- **usbdev.ru** — pacotes MPUtility, a página de arquivos e o fórum, cujos usuários documentaram o procedimento no Windows e as recuperações de NV7000.
- **量产部落 (club.liangchanba.com)** — fonte chinesa das ferramentas de produção do IG5236.
- **F3 (Fight Flash Fraud)**, de Michel Machado e colaboradores — teste de integridade; **fio**, de Jens Axboe — medição de velocidade.
- Análises de hardware (Club386, Guru3D, TechPowerUp) usadas para entender as variações de NAND do NV7000; o Rossmann Group, citado com ressalvas (site comercial), para a arquitetura do controlador.

As informações de terceiros estão marcadas como tal. O que **observamos** diretamente está em [`docs/09`](docs/09-como-funciona.md) e [`docs/exemplos/`](docs/exemplos/).

## 15. Licença

Os arquivos **deste repositório** estão sob a licença **MIT** ([`LICENSE`](LICENSE)). O código em `vendor/` (baixado por você) pertence ao autor original e tem a licença dele. Os arquivos de **firmware** pertencem a seus titulares: não são versionados neste repositório, e a ISO dos Releases os inclui sem alteração, só para a recuperação dos discos.

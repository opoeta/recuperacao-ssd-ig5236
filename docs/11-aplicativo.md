# 11 — Manual do aplicativo

O aplicativo faz o mesmo que os scripts de [`03`](03-linux-passo-a-passo.md), com as mesmas travas, mas numa janela: cada etapa é uma página, cada ação é um botão, e nada sem volta acontece sem uma confirmação explícita.

> As capturas abaixo foram feitas no [pendrive de boot](12-pendrive-live.md), numa máquina virtual, por isso o Diagnóstico diz que não há SSD nem IOMMU.

## Sumário

1. [Abrir o aplicativo](#1-abrir-o-aplicativo)
2. [Passo a passo resumido](#2-passo-a-passo-resumido)
3. [As páginas](#3-as-páginas)
4. [Console, senha e root](#4-console-senha-e-root)
5. [Onde ficam os registros](#5-onde-ficam-os-registros)
6. [Se algo der errado](#6-se-algo-der-errado)

## 1. Abrir o aplicativo

| Como | O que fazer |
|---|---|
| **Pendrive de boot** | Dê boot pelo USB: o aplicativo abre sozinho ([`12`](12-pendrive-live.md)) |
| **Instalado** | Menu de aplicativos → "Recuperação de SSD IG5236", ou `ig5236-recuperacao` no terminal |
| **Do repositório** | `./scripts/linux/janela.sh` (sem `sudo`). Ele confere GTK ≥ 4.12 e libadwaita ≥ 1.5 antes |

Para instalar a partir do repositório, use **Início → Instalar no sistema** (gera e instala o pacote `.deb`, pedindo a senha) ou `tools/empacotar.py` (veja o README).

## 2. Passo a passo resumido

1. **Desligue o PC, encaixe o SSD num slot M.2** da placa-mãe (adaptador USB não serve) e ligue o IOMMU na BIOS (Intel **VT-d**; AMD **IOMMU/AMD-Vi** e **SVM**).
2. Abra o aplicativo e leia o **Início**. Se for a primeira vez, siga o **Tutorial guiado**.
3. **Diagnóstico → Verificar.** Resolva o que ele apontar até aparecer que já dá para recuperar.
4. **Preparação:** faça os passos na ordem (cada um ganha um ✓). O último, **Preparar o SSD**, tira o SSD do uso normal do sistema.
5. **Recuperação:** se quiser, rode antes a **Simulação** (sem SSD). Depois, **Recuperar meu SSD**, responda às confirmações e **não feche nem desligue** até o fim.
6. **Corte total de energia:** desligue, chave da fonte em O (ou tire da tomada), espere 30 s e ligue. Reiniciar não basta.
7. **Pós-recuperação:** confira se o SSD voltou, veja o SMART, teste com o F3, meça a velocidade, grave o nome e desligue o APST.
8. **Registros:** guarde os registros e, se puder, [relate o resultado](10-relatar-resultado.md).

## 3. As páginas

### Início

O que o aplicativo faz, o que você precisa e os riscos. Os botões **Tutorial guiado** e **Começar** levam às próximas etapas. Fora do pendrive, aparecem também **Instalar no sistema** e **Adicionar ao menu de aplicativos**.

![Página Início](imagens/01-inicio.png)

### Tutorial guiado

Passo a passo ilustrado, em 8 etapas, com caixas para marcar o que já fez (o progresso fica salvo). Pergunta qual é o seu caso e mostra só o que vale para ele: encaixe no slot M.2, **corte total de energia** e, quando o SSD está com o firmware travado ou não aparece, o **jumper do ROM mode**.

![Tutorial guiado](imagens/02-tutorial.png)

### Diagnóstico

Somente leitura: nada é alterado. Confere a versão do Linux, o IOMMU, o acesso direto a dispositivos (VFIO / `iommufd`), o Secure Boot, os programas, o projeto de base e o firmware, e procura o SSD InnoGrit, dizendo se ele está em **ROM mode** (`1dbe:5636`) ou com o **firmware travado** (`1dbe:5236`). No topo, uma frase diz o que falta resolver. Itens com solução têm um botão ao lado (por exemplo **Ativar**).

![Diagnóstico](imagens/03-diagnostico.png)

### Preparação

Cinco passos, na ordem. O aplicativo confere sozinho o que já está feito:

1. **Instalar os programas necessários** (pede a senha).
2. **Baixar o projeto de base**: no pacote instalado ele já vem incluído.
3. **Obter o firmware**: baixa da fonte e confere o SHA-256 de cada arquivo; no pacote gerado no seu computador e no pendrive ele já vem incluído.
4. **Ativar o acesso direto ao SSD** (`iommufd`, pede a senha).
5. **Preparar o SSD**: tira o SSD do driver `nvme` para a recuperação. Ele some da lista de discos até ser devolvido. Recusa se houver algo montado nele ou se o firmware estiver travado (aí o caminho é o jumper).

![Preparação](imagens/04-preparacao.png)

### Recuperação

Um programa separado, o **executor**, faz o trabalho e segura o SSD; a janela acompanha, mostra o registro em tempo real e faz as perguntas. As fases:

| Fase | O que acontece |
|---|---|
| **1. loader** | Primeiro arquivo, ~80 s até o controlador responder. Uma confirmação, sem pausa |
| **2. programmer** | Inicializa a memória do controlador e enxerga a NAND |
| **NAND** | Mostra o fabricante da memória para você conferir com o firmware (ex.: YMTC `0x9B`). **Você confirma** |
| **3. gravação final** | Grava o rdisk. **Sem volta: apaga tudo** |

**Simulação (treino, sem SSD)** percorre o mesmo caminho com um controlador simulado, para você conhecer as telas. Se algo falha de verdade, o executor **segura** o SSD em vez de soltá-lo, e a janela diz o que fazer.

![Recuperação](imagens/05-recuperacao.png)

### Pós-recuperação

Use depois da gravação e do **corte de energia**:

1. **Corte de energia** — o botão "Já cortei a energia e liguei de novo" libera o resto.
2. **Conferir se o SSD voltou** — identidade, capacidade e firmware, com um relatório.
3. **Saúde do disco** — SMART.
4. **Testar o disco** — F3, *rápido* ou *completo*. Apaga o disco e pede confirmação. Roda em segundo plano e continua com a janela fechada.
5. **Medir a velocidade** — fio: leitura e escrita sequencial (1 MiB, fila 8) e aleatória (4 KiB, filas 32 e 1), em gráfico. Também apaga o disco.
6. **Gravar o nome** — modelo e número de série, a partir de uma lista de modelos conhecidos.
7. **Desligar o APST** — economia de energia que derruba alguns IG5236.

![Pós-recuperação](imagens/06-pos.png)

### Registros

Todos os registros guardados (diagnósticos, simulações, recuperações, testes), com filtro e o botão **Abrir pasta**. São eles que você anexa ao relatar o resultado.

![Registros](imagens/07-registros.png)

## 4. Console, senha e root

- O botão **Console**, no alto, mostra o texto técnico de tudo o que está rodando. O resto do aplicativo é visual.
- A janela roda com o seu usuário. As ações que precisam de root (instalar pacotes, isolar o SSD, gravar, F3, SMART, APST, nome) passam por um único executor, `ig5236-root`, chamado pelo **pkexec** com a política `io.github.opoeta.RecuperacaoIG5236.root`: o sistema pede a senha. No pendrive de boot, não pede.
- O F3 e a medição de velocidade rodam numa unidade do systemd: continuam mesmo se a janela fechar, e a janela retoma o acompanhamento quando abre de novo.

## 5. Onde ficam os registros

| O quê | Onde |
|---|---|
| Registros das ações com root | `/var/log/ig5236/` |
| Registros e relatórios do aplicativo | `~/.local/state/ig5236/logs/` |
| No pendrive de boot | Também copiados para a partição `RELATORIOS` (FAT32), legível no Windows |

Os registros têm o **número de série** do SSD. Ao publicar um, apague-o se preferir.

## 6. Se algo der errado

| Situação | O que fazer |
|---|---|
| O Diagnóstico não acha o SSD | Confira o slot M.2, faça um corte total de energia e clique em **Verificar**. Se não aparecer, **Como fazer o jumper…** |
| "IOMMU" ou "acesso direto" pendente | Ligue o VT-d / AMD-Vi na BIOS; use o botão **Ativar** |
| A janela fechou no meio da gravação | Abra de novo: ela se reconecta ao executor, que continua segurando o SSD |
| O SSD continua `MN-5236` depois de tudo | O corte de energia não foi completo; repita com a fonte desligada |
| O SSD sumiu do `lspci` | **Pare.** Garantia, laboratório ou técnico |

Tabela completa: [`08-solucao-de-problemas.md`](08-solucao-de-problemas.md).

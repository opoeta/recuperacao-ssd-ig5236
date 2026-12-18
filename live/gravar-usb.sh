#!/bin/bash
# Grava a ISO do sistema live num disco USB inteiro (APAGA TUDO nele).
#
#   sudo live/gravar-usb.sh dist/ig5236-live_*.iso /dev/sdX "MODELO esperado"
#
# Travas: so disco inteiro, so USB, nada dele montado como sistema, e o modelo tem que ser o
# esperado (evita gravar no disco errado se as letras sdX mudarem).
set -euo pipefail
ISO="$(realpath "${1:?informe a ISO}")"
DISCO="${2:?informe o disco, ex.: /dev/sda}"
MODELO="${3:?informe o modelo esperado do disco}"

[ "$(id -u)" = 0 ] || { echo "Rode com sudo."; exit 1; }
[ -f "$ISO" ] || { echo "ISO não encontrada: $ISO"; exit 1; }
[ "$(lsblk -dn -o TYPE "$DISCO")" = disk ] || { echo "$DISCO não é um disco inteiro."; exit 1; }
[ "$(lsblk -dn -o TRAN "$DISCO")" = usb ] || { echo "$DISCO não é um disco USB. Nada foi gravado."; exit 1; }
ATUAL="$(lsblk -dn -o MODEL "$DISCO" | sed 's/ *$//')"
[ "$ATUAL" = "$MODELO" ] || { echo "O modelo de $DISCO é '$ATUAL', não '$MODELO'. Nada foi gravado."; exit 1; }
if lsblk -ln -o MOUNTPOINTS "$DISCO" | grep -qE '^(/|/boot.*|/home|/usr|/var|\[SWAP\])$'; then
    echo "$DISCO tem partes do sistema em uso. Nada foi gravado."; exit 1
fi
TAM_ISO=$(stat -c %s "$ISO"); TAM_DISCO=$(blockdev --getsize64 "$DISCO")
[ "$TAM_DISCO" -gt "$TAM_ISO" ] || { echo "O disco é menor que a ISO."; exit 1; }

echo "Gravando $(basename "$ISO") em $DISCO ($ATUAL, $((TAM_DISCO / 1000000000)) GB). Tudo nele será apagado."
for p in $(lsblk -ln -o NAME,MOUNTPOINTS "$DISCO" | awk 'NF > 1 {print "/dev/" $1}'); do
    umount "$p"
done
udevadm settle
# tira assinaturas antigas (inclusive a copia da tabela GPT no fim do disco); o sistema pode ainda
# estar olhando o disco logo depois de desmontar, entao tenta algumas vezes
for tentativa in 1 2 3 4 5; do
    wipefs -a -q -f "$DISCO" && break
    [ "$tentativa" = 5 ] && { echo "O disco continua ocupado. Nada foi gravado."; exit 1; }
    sleep 2; udevadm settle
done
dd if="$ISO" of="$DISCO" bs=4M conv=fsync oflag=direct status=progress
sync
blockdev --rereadpt "$DISCO" || partprobe "$DISCO" || true
blockdev --flushbufs "$DISCO"
echo "Conferindo..."
if cmp -n "$TAM_ISO" "$ISO" "$DISCO"; then
    echo "Pronto: $DISCO gravado e conferido. Pode ligar o PC por ele."
else
    echo "ATENÇÃO: o que foi lido do disco não bate com a ISO."; exit 1
fi

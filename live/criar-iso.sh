#!/bin/bash
# Gera a ISO do sistema live da recuperacao IG5236: Ubuntu minimo que abre direto o aplicativo.
#
#   sudo live/criar-iso.sh dist/ig5236-recuperacao_*_all-com-firmware.deb [pasta-de-trabalho]
#
# So escreve na pasta de trabalho (padrao: live/trabalho) e na ISO final (dist/). Nao grava em
# disco nenhum. Precisa de internet (baixa os pacotes do Ubuntu) e de uns 5 GB livres.
# A ISO e pequena de proposito: sem area de trabalho, sem rede, sem drivers de video (a tela usa o
# framebuffer do firmware com renderizacao por software) e sem firmwares de dispositivos.
set -euo pipefail

AQUI="$(cd "$(dirname "$0")" && pwd)"
RAIZ_REPO="$(dirname "$AQUI")"
DEB="$(realpath "${1:?informe o pacote .deb com firmware}")"
TRAB="$(realpath -m "${2:-$AQUI/trabalho}")"
SUITE="${SUITE:-resolute}"
ESPELHO="${ESPELHO:-http://archive.ubuntu.com/ubuntu}"
VERSAO="$(dpkg-deb -f "$DEB" Version)"
SAIDA="$RAIZ_REPO/dist/ig5236-live_${VERSAO}.iso"
ROOTFS="$TRAB/rootfs"
ISO="$TRAB/iso"

[ "$(id -u)" = 0 ] || { echo "Rode com sudo."; exit 1; }
[ -f "$DEB" ] || { echo "Pacote não encontrado: $DEB"; exit 1; }
LISTA="$(dpkg-deb -c "$DEB")"
grep -q "/usr/lib/ig5236/firmware/.*\.fw" <<<"$LISTA" || {
    echo "Este pacote não traz o firmware embutido (use o -com-firmware)."; exit 1; }
for prog in mmdebstrap mksquashfs; do
    command -v "$prog" >/dev/null || { echo "Instalando $prog..."; apt-get install -y mmdebstrap squashfs-tools; break; }
done

# sem teclado: nada da geracao pode parar esperando o terminal
exec </dev/null
export DEBIAN_FRONTEND=noninteractive

# restos de uma geracao interrompida: desmonta tudo dentro da pasta de trabalho antes de apagar
solta_montagens() {
    { findmnt -rn -o TARGET | grep -F "$TRAB/" || true; } | sort -r | while read -r m; do umount -l "$m" || true; done
}
solta_montagens
if findmnt -rn -o TARGET | grep -qF "$TRAB/"; then
    echo "Ainda há algo montado dentro de $TRAB; não vou apagar."; exit 1
fi

monta() {
    mount -t proc proc "$ROOTFS/proc"
    mount --rbind /sys "$ROOTFS/sys" && mount --make-rslave "$ROOTFS/sys"
    mount --rbind /dev "$ROOTFS/dev" && mount --make-rslave "$ROOTFS/dev"
    rm -f "$ROOTFS/etc/resolv.conf" && cp -L /etc/resolv.conf "$ROOTFS/etc/resolv.conf"
}
desmonta() {
    for p in montagem dev sys proc; do
        mountpoint -q "$ROOTFS/$p" 2>/dev/null && umount -R -l "$ROOTFS/$p" || true
    done
}
trap desmonta EXIT

# SO_BOOT=1: reaproveita o sistema ja comprimido da geracao anterior e refaz so o boot e a ISO
if [ "${SO_BOOT:-}" = 1 ] && [ -s "$ISO/casper/filesystem.squashfs" ] && [ -x "$ROOTFS/usr/bin/xorriso" ]; then
    echo "== reaproveitando o sistema de $TRAB (só o boot e a ISO serão refeitos)"
else
# REAPROVEITA_BASE=1: reaproveita o sistema base ja baixado e refaz da configuracao em diante
if [ "${REAPROVEITA_BASE:-}" = 1 ] && [ -x "$ROOTFS/usr/bin/python3" ]; then
    echo "== 1/5 reaproveitando o sistema base de $ROOTFS"
    rm -rf --one-file-system "$ISO" "$TRAB/initrd"
    mkdir -p "$ISO"/{casper,boot/grub,.disk}
else
echo "== 1/5 sistema base ($SUITE) em $ROOTFS"
rm -rf --one-file-system "$TRAB"
mkdir -p "$TRAB" "$ISO"/{casper,boot/grub,.disk}
PACOTES=(
    # boot live e sistema minimo
    linux-image-generic initramfs-tools casper systemd-sysv udev dbus dbus-user-session libpam-systemd
    kmod util-linux fdisk
    # sessao grafica minima: so o compositor de quiosque e as bibliotecas do aplicativo
    cage xkb-data python3 python3-gi gir1.2-gtk-4.0 gir1.2-adw-1 adwaita-icon-theme
    fonts-cantarell fonts-dejavu-core locales tzdata polkitd pkexec
    # o que o aplicativo usa
    pciutils nvme-cli smartmontools f3 fio parted e2fsprogs dosfstools
)
mmdebstrap --variant=minbase --components="main restricted universe" \
    --aptopt='APT::Install-Recommends "false"' \
    --dpkgopt='path-exclude=/usr/share/doc/*' --dpkgopt='path-include=/usr/share/doc/*/copyright' \
    --dpkgopt='path-exclude=/usr/share/man/*' --dpkgopt='path-exclude=/usr/share/info/*' \
    --dpkgopt='path-exclude=/usr/share/locale/*' --dpkgopt='path-include=/usr/share/locale/pt_BR/*' \
    --dpkgopt='path-include=/usr/share/locale/pt/*' --dpkgopt='path-include=/usr/share/locale/locale.alias' \
    --include="$(IFS=,; echo "${PACOTES[*]}")" \
    "$SUITE" "$ROOTFS" "$ESPELHO"
fi

echo "== 2/5 aplicativo e configuracao"
monta
cp "$DEB" "$ROOTFS/tmp/app.deb"
# os arquivos do repositorio sao da pessoa que gera a ISO: no sistema live tudo e do root
cp -a --no-preserve=ownership "$AQUI/raiz/." "$ROOTFS/"
( cd "$AQUI/raiz" && find . -mindepth 1 -printf '%P\n' ) | while read -r f; do
    chown -h root:root "$ROOTFS/$f"; [ -L "$ROOTFS/$f" ] || chmod go-w "$ROOTFS/$f"
done
chown root:root "$ROOTFS" "$ROOTFS/etc" "$ROOTFS/usr" "$ROOTFS/usr/local"
chmod 755 "$ROOTFS" "$ROOTFS/etc" "$ROOTFS/usr" "$ROOTFS/usr/local"
chmod 440 "$ROOTFS/etc/sudoers.d/ig5236"
cat > "$ROOTFS/tmp/configurar.sh" <<'FIM'
set -e
export DEBIAN_FRONTEND=noninteractive
# ferramentas de montar a ISO de uma geracao anterior (REAPROVEITA_BASE) nao vao para o sistema
apt-get purge -y grub-pc-bin grub-efi-amd64-signed shim-signed xorriso mtools 2>/dev/null || true
apt-get autoremove -y --purge 2>/dev/null || true
apt-get update
apt-get install -y --no-install-recommends /tmp/app.deb
# a pessoa do sistema live ja vem pronta (o casper nao consegue cria-la no sistema minimo), sem senha
if ! id ig5236 >/dev/null 2>&1; then
    useradd -m -U -u 1000 -s /bin/bash -c "Recuperacao IG5236" ig5236
fi
passwd -d ig5236
install -m 644 -o ig5236 -g ig5236 /etc/skel/.bash_profile /home/ig5236/.bash_profile
rm -f /tmp/app.deb
echo "pt_BR.UTF-8 UTF-8" > /etc/locale.gen
locale-gen
echo "LANG=pt_BR.UTF-8" > /etc/default/locale
ln -sf /usr/share/zoneinfo/America/Sao_Paulo /etc/localtime
echo ig5236 > /etc/hostname
printf '127.0.0.1 localhost\n127.0.1.1 ig5236\n' > /etc/hosts
systemctl enable ig5236-pendrive.service ig5236-copia.timer ig5236-diagnostico.timer
# nada de rede, atualizacoes ou tarefas em segundo plano no live
for u in apt-daily.timer apt-daily-upgrade.timer e2scrub_all.timer fstrim.timer motd-news.timer; do
    systemctl mask "$u" 2>/dev/null || true
done
KVER="$(ls /lib/modules | sort -V | tail -1)"
# o aplicativo precisa do vfio-pci e do iommufd: se o kernel basico nao tiver, instala o extra
modinfo -k "$KVER" vfio-pci >/dev/null 2>&1 && modinfo -k "$KVER" iommufd >/dev/null 2>&1 || \
    apt-get install -y --no-install-recommends "linux-modules-extra-$KVER"
modinfo -k "$KVER" vfio-pci >/dev/null && modinfo -k "$KVER" iommufd >/dev/null
# modulos que o live nunca usa (video, rede, som, camera...): menos tamanho
M="/lib/modules/$KVER/kernel"
rm -rf "$M"/drivers/gpu/drm/{amd,i915,xe,nouveau,nova,radeon} "$M"/drivers/gpu/nova-core "$M"/drivers/net "$M"/drivers/media "$M"/sound \
       "$M"/drivers/infiniband "$M"/drivers/staging "$M"/net/wireless "$M"/net/bluetooth "$M"/drivers/bluetooth \
       "$M"/drivers/iio "$M"/drivers/isdn "$M"/net/mac80211
depmod "$KVER"
update-initramfs -c -k "$KVER" 2>/dev/null || update-initramfs -u -k "$KVER"
apt-get clean
rm -f /tmp/configurar.sh
FIM
chroot "$ROOTFS" /bin/bash /tmp/configurar.sh

echo "== 3/5 kernel, initrd e sistema comprimido"
KVER="$(ls "$ROOTFS/lib/modules" | sort -V | tail -1)"
cp "$ROOTFS/boot/vmlinuz-$KVER" "$ISO/casper/vmlinuz"
cp "$ROOTFS/boot/initrd.img-$KVER" "$ISO/casper/initrd"
# o casper so aceita a midia que tiver o mesmo uuid gravado no initrd
mkdir -p "$TRAB/initrd"
unmkinitramfs "$ISO/casper/initrd" "$TRAB/initrd"
UUIDCONF="$(find "$TRAB/initrd" -path '*conf/uuid.conf' | head -1)"
[ -n "$UUIDCONF" ] && cp "$UUIDCONF" "$ISO/.disk/casper-uuid-generic"
echo "Recuperacao IG5236 $VERSAO (Ubuntu $SUITE amd64)" > "$ISO/.disk/info"
desmonta
mksquashfs "$ROOTFS" "$ISO/casper/filesystem.squashfs" -noappend -comp xz -b 1M -Xbcj x86 -wildcards \
    -e 'boot/vmlinuz*' 'boot/initrd*' 'boot/System.map*' 'boot/grub' 'proc/*' 'sys/*' 'dev/*' 'run/*' 'tmp/*' 'var/lib/apt/lists/*' 'var/cache/*' 'var/log/*' \
       'etc/resolv.conf' 'montagem' 
du -sx --block-size=1 "$ROOTFS" | cut -f1 > "$ISO/casper/filesystem.size"

echo "== 4/5 carregador de boot (BIOS e UEFI, com Secure Boot)"
# as ferramentas de montar a ISO vao para o rootfs so agora (ficam fora do squashfs)
monta
chroot "$ROOTFS" /bin/bash -c "apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y \
    --no-install-recommends grub-pc-bin grub-efi-amd64-signed shim-signed grub-common xorriso mtools dosfstools"
fi
mountpoint -q "$ROOTFS/proc" || monta
cat > "$ISO/boot/grub/grub.cfg" <<'FIM'
set timeout=5
set default=0
insmod all_video
set gfxmode=1280x800,1024x768,auto
set gfxpayload=keep
set menu_color_normal=white/black
set menu_color_highlight=black/light-gray
search --no-floppy --set=root --file /.disk/info
menuentry "Recuperação de SSD IG5236" {
    linux /casper/vmlinuz boot=casper nopersistent noprompt quiet loglevel=3 nomodeset intel_iommu=on amd_iommu=on iommu=pt nvme_core.default_ps_max_latency_us=0 fsck.mode=skip ---
    initrd /casper/initrd
}
menuentry "Recuperação de SSD IG5236 (diagnóstico: mensagens na tela e registro detalhado)" {
    linux /casper/vmlinuz boot=casper nopersistent noprompt ig5236.depurar systemd.show_status=1 nomodeset intel_iommu=on amd_iommu=on iommu=pt nvme_core.default_ps_max_latency_us=0 fsck.mode=skip ---
    initrd /casper/initrd
}
menuentry "Desligar" {
    halt
}
FIM
mkdir -p "$ISO/boot/grub/i386-pc" "$ISO/EFI/boot" "$TRAB/efi"
# o grub assinado do Ubuntu procura o grub.cfg na pasta de onde subiu (EFI/boot na particao EFI)
cat > "$ISO/EFI/boot/grub.cfg" <<'FIM'
search --no-floppy --set=root --file /.disk/info
set prefix=($root)/boot/grub
configfile ($root)/boot/grub/grub.cfg
FIM
# e o grub assinado subindo como CD (El Torito) procura em /EFI/ubuntu da propria ISO
mkdir -p "$ISO/EFI/ubuntu"
cp "$ISO/EFI/boot/grub.cfg" "$ISO/EFI/ubuntu/grub.cfg"
cat > "$TRAB/early.cfg" <<'FIM'
search --no-floppy --set=root --file /.disk/info
set prefix=($root)/boot/grub
FIM
SHIM="$(ls "$ROOTFS"/usr/lib/shim/shimx64.efi.signed.latest "$ROOTFS"/usr/lib/shim/shimx64.efi.signed 2>/dev/null | head -1)"
cp "$SHIM" "$ISO/EFI/boot/bootx64.efi"
cp "$ROOTFS/usr/lib/grub/x86_64-efi-signed/grubx64.efi.signed" "$ISO/EFI/boot/grubx64.efi"
cp "$ROOTFS/usr/lib/shim/mmx64.efi" "$ISO/EFI/boot/mmx64.efi"
mkdir -p "$ROOTFS/montagem"
mount --bind "$TRAB" "$ROOTFS/montagem"
chroot "$ROOTFS" /bin/bash -euc '
    T=/montagem
    cp /usr/lib/grub/i386-pc/*.mod /usr/lib/grub/i386-pc/*.lst $T/iso/boot/grub/i386-pc/
    grub-mkimage -O i386-pc -o $T/core.img -c $T/early.cfg -p /boot/grub \
        biosdisk iso9660 part_msdos search search_fs_file normal configfile linux echo test all_video gfxterm
    cat /usr/lib/grub/i386-pc/cdboot.img $T/core.img > $T/iso/boot/grub/i386-pc/eltorito.img
    cp /usr/lib/grub/i386-pc/boot_hybrid.img $T/boot_hybrid.img
    rm -f $T/efi.img
    mkfs.vfat -C -n IG5236_EFI $T/efi.img 8192 >/dev/null
    mmd -i $T/efi.img ::/EFI ::/EFI/boot ::/EFI/ubuntu
    mcopy -i $T/efi.img $T/iso/EFI/boot/bootx64.efi $T/iso/EFI/boot/grubx64.efi $T/iso/EFI/boot/mmx64.efi \
        $T/iso/EFI/boot/grub.cfg ::/EFI/boot/
    mcopy -i $T/efi.img $T/iso/EFI/boot/grub.cfg ::/EFI/ubuntu/
'

echo "== 5/5 ISO"
mkdir -p "$(dirname "$SAIDA")"
chroot "$ROOTFS" xorriso -as mkisofs -r -V "IG5236_LIVE" -J -joliet-long -l -iso-level 3 \
    -o "/montagem/saida.iso" \
    --grub2-mbr /montagem/boot_hybrid.img -partition_offset 16 --mbr-force-bootable \
    -append_partition 2 28732ac11ff8d211ba4b00a0c93ec93b /montagem/efi.img -appended_part_as_gpt \
    -iso_mbr_part_type a2a0d0ebe5b9334487c068b6b72699c7 \
    -c boot.catalog -b boot/grub/i386-pc/eltorito.img -no-emul-boot -boot-load-size 4 -boot-info-table \
    --grub2-boot-info \
    -eltorito-alt-boot -e --interval:appended_partition_2:all:: -no-emul-boot \
    /montagem/iso
mv "$TRAB/saida.iso" "$SAIDA"
chown --reference="$RAIZ_REPO" "$SAIDA" 2>/dev/null || true
( cd "$(dirname "$SAIDA")" && sha256sum "$(basename "$SAIDA")" > "$(basename "$SAIDA").sha256" )
ls -lh "$SAIDA"
echo "Pronto: $SAIDA (contém o firmware: uso próprio, não publique)"

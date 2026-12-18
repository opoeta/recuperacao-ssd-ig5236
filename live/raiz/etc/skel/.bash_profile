# Sistema live da recuperacao IG5236: no primeiro terminal, abre direto o aplicativo.
if [ "$(tty)" = /dev/tty1 ]; then
    exec /usr/local/bin/ig5236-sessao
fi

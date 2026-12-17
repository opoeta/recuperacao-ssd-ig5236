#!/usr/bin/env bash
# Abre o aplicativo grafico (GTK 4 + libadwaita). Rode SEM sudo: o aplicativo nao precisa de root
# e pede a senha sozinho quando precisa. O aplicativo em si e tools/janela.py (o atalho do menu
# aponta direto para ele); este script so confere antes se o sistema tem o que ele precisa.
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
if [ "$(id -u)" = "0" ]; then
    echo "Abra com o seu usuario comum, sem sudo: o aplicativo pede a senha quando precisa." >&2
    exit 1
fi
if ! python3 -c 'import gi; gi.require_version("Gtk", "4.0"); gi.require_version("Adw", "1")' 2>/dev/null; then
    echo "Faltam o PyGObject, o GTK 4 ou a libadwaita. No Ubuntu/Debian:" >&2
    echo "  sudo apt install python3-gi gir1.2-gtk-4.0 gir1.2-adw-1" >&2
    exit 1
fi
# versoes minimas: GTK 4.12 e libadwaita 1.5 (a mesma regra de janela_modelo.versoes_ok)
if ! AVISO="$(python3 -B -c '
import sys, gi
gi.require_version("Gtk", "4.0"); gi.require_version("Adw", "1")
from gi.repository import Gtk, Adw
sys.path.insert(0, sys.argv[1])
import janela_modelo as J
ok, texto = J.versoes_ok((Gtk.get_major_version(), Gtk.get_minor_version()),
                         (Adw.get_major_version(), Adw.get_minor_version()))
print(texto)
sys.exit(0 if ok else 1)' "$ROOT/tools" 2>/dev/null)"; then
    echo "${AVISO:-Nao foi possivel conferir as versoes do GTK e da libadwaita (minimo: GTK 4.12 e libadwaita 1.5).}" >&2
    exit 1
fi
exec python3 -B "$ROOT/tools/janela.py" "$@"

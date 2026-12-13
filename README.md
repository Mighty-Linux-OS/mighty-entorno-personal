# Mighty Entorno personal

[**Mighty Linux OS**](https://github.com/Mighty-Linux-OS) · Linux 4 everyone

Guarda y restaura configuraciones de GNOME y Cinnamon mediante respaldos cifrados con GnuPG. Permite migrar en ambos sentidos y entre equipos con el mismo escritorio.

## Primeros pasos

Consultá la ayuda antes de crear un respaldo. Para generar el paquete de Debian o Mint se necesita dpkg-deb.

```sh
python3 app/personal/backup.py --help
python3 scripts/package-personal.py
```

El paquete se genera en `output/mighty-personal/`. Probá la restauración con datos ficticios en una cuenta descartable. Entre escritorios se filtran las claves compatibles. Guardá la contraseña separada del respaldo.

[Guía de respaldo](app/personal/backup-guide-es.txt) · [Empaquetado](scripts/package-personal.py)

## Pruebas

Desde la raíz del proyecto, ejecutá `python3 -m unittest discover -s tests -v`.

## Licencia y responsabilidad

El [código propio](LICENSE) se distribuye bajo la [GPL versión 3 o posterior](COPYING). GnuPG y las utilidades del escritorio se instalan por separado.

Mighty es una distribución personal. La instalación y el uso quedan bajo la exclusiva responsabilidad de quien utiliza el software. Se ofrece sin garantías. En la medida permitida por la legislación aplicable, los autores y colaboradores no responden por daños derivados de su uso. Consultá los apartados 15 a 17 de la licencia.

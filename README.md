# PixyXend

Pasa archivos y el portapapeles entre tu PC con Windows y el teléfono (app **Pixybay › Envío**) usando el hotspot del teléfono. No necesitas cables, IPs ni emparejar nada.

## Descargar

1. Descarga el programa: **[PixyXend (ZIP)](https://github.com/ellyxeo-apps/PixyXend/archive/refs/heads/main.zip)**.
2. Antes de extraerlo: clic derecho en el ZIP › **Propiedades** › marca **Desbloquear** › Aceptar.
3. Extráelo donde quieras (por ejemplo `Documentos\PixyXend`).
4. Abre **`Abrir PixyXend.bat`**. Es portátil: trae su propio Python y no instala nada en el sistema.

La primera vez crea su acceso directo, se agrega al inicio de Windows y añade **Enviar a › Teléfono (PixyXend)** al menú del Explorador. Después queda en la bandeja, junto al reloj.

## Uso

1. En el teléfono activa el hotspot y abre Pixybay (Envío queda activo en segundo plano).
2. Conecta la PC a ese Wi-Fi. PixyXend se conecta solo (puerto 47821).

- **Del teléfono a la PC:** Pixybay › menú › Herramientas › Envío, o compartir › PixyXend. Los archivos llegan a la carpeta Descargas de la PC.
- **De la PC al teléfono:** arrastra archivos al recuadro, usa **Archivos…** / **Carpeta…**, o clic derecho › Enviar a › Teléfono (PixyXend). Llegan a la carpeta Download del teléfono.
- **Portapapeles:** el texto copiado en un lado aparece en el otro (se puede desactivar en ⋯).

Cerrar la ventana no detiene PixyXend. Para salir: clic derecho en el icono de la bandeja › Salir.

## Contenido

- `app/`: el programa (Python + PySide6).
- `runtime/`: Python 3.10 y PySide6 portátiles.
- `Abrir PixyXend.bat`: el lanzador.

Más detalles en `LEEME.txt`.

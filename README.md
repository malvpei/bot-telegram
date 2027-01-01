# Bot de Telegram para videos desde Instagram

Este proyecto monta un bot de Telegram que:

- lee `accounts.txt` y `accounts_women.txt` con las cuentas de Instagram a usar
- pregunta tipo de video e idioma mediante un wizard corto
- descarga una vez una biblioteca local por cuenta y luego selecciona desde disco
  (sin reutilizar imágenes entre videos, salvo `imagen6.png`)
- elige automáticamente las fotos según reglas para `tipo 1` o `tipo 2`
- genera el texto en español o en inglés
- evita repetir el mismo guion seguido y mantiene un historial de firmas
- renderiza un video vertical `.mp4` listo para subir
- crea carruseles promocionales de ParkEz con `/createp`: Mujer, Hombre y mode3
  con texto separado, Tools con texto incrustado, Consejos con diseño + foto R2,
  o Apps iPhone con cinco fotos y fichas de aplicaciones
- crea consejos para estudiantes con `/g` y GoGraduate, acompañados de una foto de R2

## Lo que hace el pipeline

- **Tipo 1** — 7 slides, narrativa junio → noviembre con una única cuenta.
  Slide 6 es siempre `imagen6.png` (octubre). El texto de octubre menciona
  obligatoriamente Dropradar. Nunca se mezclan imágenes de dos cuentas en el
  mismo video.
- **Tipo 2** — 5 slides, hook con cara visible preferente, 4 consejos. Slide
  3 es `imagen6.png` y menciona Dropradar. Los textos se sanean de `;`, `—`,
  `–`, `―` y variantes Unicode similares antes de devolverse. Permite
  estética lifestyle / lujo en las imágenes.

Ambos tipos:

- Reservan atómicamente las IDs de imagen antes de empezar a renderizar, así
  dos jobs en paralelo no pueden coger la misma foto.
- Empalman el texto con el slide **por rol**, no por posición, así un cambio
  de orden nunca desincroniza el texto de octubre con la imagen de septiembre.
- Mantienen un historial acotado (`HISTORY_MAX_PER_BUCKET`) de firmas para
  que el dedup no degenere con el tiempo.
- La imagen del hook se entrega limpia; su texto se envía como un mensaje
  independiente antes del álbum. El hook se conserva también en el guion.
- En las demás fotos, colocan el texto en huecos sin caras, con preferencia por el
  pecho. La búsqueda distingue las caras del cuerpo y conserva 160 px arriba
  y 230 px abajo en un lienzo de 1080×1920 (proporcionales en otras resoluciones)
  para permitir la edición posterior. La búsqueda solo cambia la posición:
  nunca reduce el texto para encajarlo en un hueco. La posición se conserva
  durante el zoom y tiene en cuenta el recorrido de las caras.

## Heurísticas — limitaciones importantes

- La detección de **paisaje** combina aspect ratio, un ratio aproximado de
  "cielo" en el tercio superior (HSV) y palabras clave del caption. Es una
  heurística — no es un clasificador visual real.
- La detección de **lujo extremo** (para excluir tipo 1) mira keywords del
  caption **y** un score visual aproximado (reflejos dorados o cromados).
  Sigue siendo débil: un Ferrari con caption vacío puede pasar.
- La selección de fotos usa Haar cascade (OpenCV). Para **colocar el texto**,
  el render combina YuNet, cascadas frontales/de perfil y estimaciones de ojos
  y cabeza. El modelo YuNet se incluye en `assets/models/yunet`, funciona sin
  conexión y permite continuar con las cascadas si no está disponible. Sigue
  habiendo falsos positivos y negativos; no identifica al usuario. Si ninguna
  posición permite evitar todas las caras, prioriza el menor solapamiento
  conservando los márgenes de edición.
- El score de **día / buena iluminación** se basa en brillo medio. Un
  estudio bien iluminado pasa aunque la foto no sea de día.

Si necesitas garantías fuertes sobre estas reglas, engancha un clasificador
visual externo.

## Estructura

```
app/
  config.py      — carga de .env y paths
  instagram.py   — login diferido, sesión persistente, retries con backoff
  selector.py    — scoring, asignación por rol, fallback de paisaje
  texts.py       — guiones es/en, coherencia monetaria, validación de tokens
  gograduate.py  — consejos de estudio y copy rotativo para /g
  gograduate_social.py — veinte variantes de copy para cada grupo de consejos
  render.py      — render vertical, fallback de fuentes, enforce de tamaño
  state.py       — JSON + filelock cross-proceso, writes atómicos
  service.py     — orquestación, reserva atómica, limpieza de outputs
  bot.py         — handlers del bot, error handler que responde al chat
assets/
  fixed/imagen6.png      — imagen fija obligatoria
  fixed/parkez_male.png  — cierre limpio de ParkEz para Hombre
  fixed/parkez_female.png — cierre limpio de ParkEz para Mujer
  gograduate.png          — icono oficial de GoGraduate con fondo transparente
  fonts/*.ttf            — opcional, fuentes preferidas para el render
cartools/
  iconos/radarbot.png    — icono de RadarBot para `/createp` Tools
  iconos/parkez.png      — icono de ParkEz para `/createp` Tools
  iconos/waze.png        — icono de Waze para `/createp` Tools
  iconos/google_maps.png — icono de Google Maps para `/createp` Tools
  iconos/midgt.png       — icono de miDGT para `/createp` Tools
data/
  downloads/             — cache de imágenes por cuenta
  outputs/users/<telegram_user_id>/<job_id>/ — salidas aisladas por usuario
  state/                 — JSON de used_media, pool, cooldowns, jobs, sesión IG
```

## Instalación

Requiere **Python 3.10 o superior** (usa PEP 604 y genéricos nativos de
dict / set).

```bash
cd bot-telegram
python -m venv .venv
# Windows: .venv\Scripts\activate   |   Linux/macOS: source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env   # Windows: copy .env.example .env
```

Coloca la imagen fija:

```
assets/fixed/imagen6.png
assets/fixed/parkez_male.png
assets/fixed/parkez_female.png
cartools/iconos/radarbot.png
cartools/iconos/parkez.png
cartools/iconos/parkez_tools.png
cartools/iconos/waze.png
cartools/iconos/google_maps.png
cartools/iconos/midgt.png
```

(o indica otra ruta absoluta en `FIXED_IMAGE_PATH`).

Opcionalmente, deja una o dos fuentes `.ttf` en `assets/fonts/` (una bold y
una regular). Si no, el renderer usa las fuentes del sistema y, en último
caso, la bitmap por defecto de Pillow.

## Configuración

Todas las variables viven en `.env`. Las interesantes:

| Variable | Default | Qué hace |
|---|---|---|
| `TELEGRAM_BOT_TOKEN` | — | token del bot (obligatorio) |
| `TELEGRAM_ALLOWED_CHAT_IDS` | vacío = todos | coma-separado, whitelist |
| `DATA_DIR` | `data` local, `/app/data` en Docker | carpeta persistente para memoria, cache y outputs |
| `INSTAGRAM_USERNAME` / `INSTAGRAM_PASSWORD` | vacío | login opcional |
| `INSTAGRAM_SESSION_PATH` | `data/state/instagram_session` | session file de instaloader |
| `FIXED_IMAGE_PATH` | `assets/fixed/imagen6.png` | ubicación de imagen6 |
| `ACCOUNTS_FILE` | `accounts.txt` | archivo con cuentas (una por línea) |
| `WOMEN_ACCOUNTS_FILE` | `accounts_women.txt` | cuentas femeninas usadas por `/createp` |
| `MAX_POSTS_PER_ACCOUNT` | 100 | posts con foto a escanear por cuenta |
| `DYNAMIC_PICK_MAX_POSTS_PER_ACCOUNT` | 24 | posts maximos por cuenta cuando `/create` cae a busqueda dinamica fuera del pool |
| `MAX_URLS_PER_JOB` | 8 | URLs máximas por job (del archivo) |
| `POOL_TARGET_IMAGES` | 100 | fotos disponibles que `/download_pool` intenta mantener en el pool |
| `POOL_LOW_STOCK_THRESHOLD` | 12 | aviso cuando el pool baja de este stock |
| `ACCOUNT_COOLDOWN_DAYS` | 30 | cooldown de cuenta tras revisar sus fotos |
| `VIDEO_WIDTH/HEIGHT/FPS` | 1080/1920/30 | render vertical |
| `SLIDE_SECONDS` | 3.8 | duración de cada slide |
| `TRANSITION_SECONDS` | 0.35 | fade entre slides |
| `MAX_VIDEO_SIZE_MB` | 48 | si se supera, reencode automático |
| `HISTORY_MAX_PER_BUCKET` | 200 | tope del historial de firmas |
| `DOWNLOAD_RETRIES` | 3 | reintentos por imagen |
| `DOWNLOAD_BACKOFF_SECONDS` | 1.5 | backoff base exponencial |
| `OUTPUT_RETENTION_DAYS` | 7 | días que se guardan outputs |
| `ACCOUNT_CACHE_TTL_HOURS` | 0 | 0 = cache permanente; las cuentas ya descargadas se leen de `data/downloads/<cuenta>` |
| `ACCOUNT_PICK_ATTEMPTS` | 0 | objetivo inicial heredado; el selector puede seguir probando más cuentas para evitar falsos "sin imágenes" |
| `R2_TYPE_4_IMAGE_PREFIX` | `4` | carpeta R2 de la imagen limpia que acompaña al Tipo 4 - Consejos |
| `R2_GOGRADUATE_IMAGE_PREFIX` | `c` | carpeta R2 de la imagen limpia que acompaña a `/g`, dentro de `R2_BUCKET` |
| `R2_TYPE_5_IMAGE_PREFIX` | `tipo4/imagenstipo4` | carpeta R2 de las tres fotos del Tipo 5 y su lote prioritario |
| `R2_CARTOOLS_IMAGE_PREFIX` | `cartools` | carpeta dentro de `R2_BUCKET` recorrida por la cola cíclica de imágenes limpias de `/createp` Tools |
| `R2_PARKEZ_ADVICE_IMAGE_PREFIX` | misma carpeta que Tools | carpeta de la imagen adicional de `/createp` Consejos; tiene su propia cola aunque use los mismos archivos |
| `R2_PARKEZ_APPS_IMAGE_PREFIX` | `apps` | carpeta de los cinco fondos de `/createp` Apps iPhone dentro de `R2_BUCKET` (`videos/apps/`); requiere cinco fotos de contenido distinto |

### Instagram y 2FA

El login se hace **diferido**: la primera vez que un job necesita descargar
algo. Si Instagram pide 2FA, genera un session file localmente con:

```bash
instaloader --login <usuario>
```

y coloca el archivo resultante en `INSTAGRAM_SESSION_PATH`. El bot lo
reutiliza en arranques posteriores.

## Uso

### Preparar las cuentas

Copia `accounts.example.txt` a `accounts.txt` y añade una cuenta por línea.
Se aceptan URLs (`https://instagram.com/usuario`), `@usuario` o solo
`usuario`. Las líneas vacías y lo que vaya después de `#` se ignoran. El
archivo se relee en cada `/create`, así que puedes editarlo sin reiniciar
el bot.

### Comandos

```text
/start        — abre el panel de marcas
/menu         — vuelve a Inicio desde cualquier selección
/help         — flujo y notas
/accounts     — lista las cuentas cargadas
/sync         — descarga una vez la biblioteca local por cuenta
/download_pool — rellena el pool precargado de fotos aptas
/pool         — muestra el stock del pool por tipo y cuenta
/create       — lanza el wizard (tipo → idioma → render)
/story_carousel [es|en] — crea una historia IA a partir de una foto que envíes
/createp      — crea un carrusel ParkEz para Mujer, Hombre, Tools, mode3, Consejos o Apps iPhone
/g            — abre el menú de GoGraduate (Tipo 1: consejos para estudiantes)
/wizard       — alias de /create
/cancel       — cancela la selección actual (no interrumpe una generación iniciada)
/tiktok       — borradores de TikTok: estado, enlace para conectar la cuenta, probar (propietario)
```

### Navegación por botones

Tras actualizar y reiniciar el bot, `/start` y `/menu` muestran un panel breve
con accesos a **Dropradar**, **ParkEz** y **gograduate.io**, además de Ayuda y
Estado y herramientas. No hace falta memorizar comandos para crear contenido.
El menú nativo de Telegram se configura al arrancar con los comandos habituales.

Los formatos tienen nombres descriptivos; Dropradar muestra directamente sus
tipos sin el paso adicional de elegir Hombres. Si faltan cuentas, siguen
disponibles los consejos, las comparaciones, Historia IA y los videos R2. Las selecciones
de texto, idioma y estilo incluyen indicadores de paso y botones Atrás,
Inicio y Cancelar. Las pantallas se actualizan en el mismo mensaje.

Al terminar una entrega se puede crear otra pieza de la misma marca o volver
a Inicio. Las fotos de una misma cuenta conservan sus controles anteriores;
solo el propietario ve «Eliminar cuenta», acompañado del aviso de que modifica
la lista compartida. Para los demás usuarios se mantiene «Pasar cuenta».

Estado y herramientas permite consultar fotos, memoria y cuentas. La consulta
de programación conserva el acceso exclusivo del propietario y no activa,
desactiva ni migra horarios. Los comandos avanzados siguen funcionando.
Cambiar de marca o cancelar descarta solo la selección, no las colas ni el
historial. Los botones antiguos de otra marca o formato vuelven a Inicio y
los accesos se comprueban de nuevo antes de ejecutar una acción.

El **Tipo 4** genera una imagen vertical de consejos y no necesita cuentas de
Instagram. Rota entre sus cinco diseños y cuatro guiones en español e inglés;
el último consejo siempre recomienda Dropradar. Cada diseño (negro, blanco,
ilustrado, editorial y marrón) sale en ambas versiones: con el nombre en verde
y con el nombre en el mismo color que el resto del texto. El icono de la app
aparece en el paso 4 de la plantilla ilustrada y en el paso 5 de la editorial.
Incluye 39 pares de título y
descripción por idioma, vinculados a los consejos de cada guion. Cada guion
recorre sus propios textos antes de repetirlos, también al reiniciar el ciclo
general. Cada entrega incluye fuera de la imagen el hook fijo del dropshipper
millonario en el idioma seleccionado. El consejo de Dropradar usa el mismo
texto en todos los diseños de cada idioma. Como segunda
imagen, una foto limpia del prefijo R2 configurado por
`R2_TYPE_4_IMAGE_PREFIX` (`4` por defecto). Las fotos R2 recorren una cola
cíclica propia y solo avanzan cuando la entrega se genera correctamente.
Para priorizar un lote, sube las fotos a `4/priority/`. Las fotos nuevas
salen primero y la cola retoma la siguiente foto que tenía pendiente. Las
fotos del lote pasan a formar parte de las vueltas siguientes del catálogo.
**Historia IA · Desde una foto** vuelve a estar disponible en `/create`, también
sin cuentas de Instagram. Al elegir español o inglés, toma la siguiente foto
del banco R2 y genera seis escenas ilustradas; la foto original cierra el
carrusel. Para usar una foto propia, elige `/story_carousel [es|en]` y envíala
cuando el bot la pida. El comando también aparece en el menú nativo de Telegram.
Este formato utiliza fal.ai y mantiene el modelo configurado en
`STORY_FAL_MODEL` (`openai/gpt-image-2/edit` por defecto).

El flujo **/g → Tipo 1** genera una imagen PNG de consejos en español y una
segunda imagen limpia del prefijo `c/` dentro de `R2_BUCKET` (bucket `videos`
en Cloudflare). Se configura con `R2_GOGRADUATE_IMAGE_PREFIX=c`, no con un bucket
independiente llamado `c`. Las dos imágenes se entregan en un único álbum de
documentos sin compresión, con la foto de R2 ajustada al mismo formato vertical.
La cola de fotos es independiente de Dropradar: prioriza las subidas más nuevas,
deduplica objetos por contenido y no repite una imagen hasta terminar la vuelta.
Las incorporaciones nuevas pasan delante de las anteriores aún pendientes.
Alterna entre las tarjetas ilustradas y la lista editorial de cinco filas del
Tipo 4 de `/create`. En la versión de tarjetas se omite el cuarto consejo del
grupo original y la promoción queda renumerada como 4; la lista editorial
conserva los cinco consejos y coloca el icono oficial de GoGraduate en el paso 5.
La descripción se ajusta al número de consejos y al contenido que
realmente aparece. Rota entre cuatro
grupos de consejos: recordar sin mirar, espaciar repasos, mezclar ejercicios y
revisar errores. El último punto siempre recomienda `gograduate.io`, también
usado en los títulos y descripciones, y conserva el
texto promocional solicitado. Su icono es el birrete oficial negro y dorado,
tomado del recurso transparente aprobado de la aplicación GoGraduate
(`mobile/assets/gograduate-browser-symbol.png`) y incluido en
`assets/gograduate.png`; no utiliza el icono de Dropradar.
El hook alterna entre las dos frases literales solicitadas:

- «Un amigo que entro en Oxford me dio el consejo numero #1 para aprobar cualquier examen»
- «Un amigo que se graduo en biomedicina con matricula de honor me dio el consejo numero #1 para aprobar cualquier examen»

El hook, el título y la descripción con hashtags se envían como tres mensajes
independientes antes del álbum. Hay veinte pares de título y descripción para
cada grupo de consejos (ochenta títulos distintos en total). Cada entrega recibe
un solo par; cada grupo agota sus veinte variantes antes de repetirlas. La
descripción reproduce únicamente los consejos presentes en el diseño elegido,
sin volver a incluir el cuarto consejo omitido en la versión de tarjetas.
Las colas propias `DATA_DIR/state/gograduate_type_1_queue.json` (consejos) y
`DATA_DIR/state/gograduate_type_1_design_queue.json` (diseños),
`DATA_DIR/state/gograduate_image_queue.json` (fotos),
`DATA_DIR/state/gograduate_hook_queue.json` (hooks) y
`DATA_DIR/state/gograduate_social_students-01_queue.json` a
`DATA_DIR/state/gograduate_social_students-04_queue.json` (copy por grupo)
persisten tras reinicios y solo avanzan cuando se generan correctamente las dos
imágenes y el guion. Este flujo no utiliza Instagram ni modifica las rotaciones
de otros tipos. Si `c/` está vacía o una imagen falla, no se consumen las colas ni
se sustituyen las fotos por otras de Dropradar.
Los consejos de estudio se basan en prácticas de
[recuperación de memoria](https://www.psychologicalscience.org/journals/psychological-science/j.1467-9280.2006.01693.x/),
[repaso espaciado](https://www.psychologicalscience.org/journals/psychological-science/0956797615617778/)
y [ejercicios intercalados](https://pubmed.ncbi.nlm.nih.gov/24578089/).

El flujo **/createp** permite elegir Mujer, Hombre, Tools, mode3, Consejos o Apps iPhone. Para Mujer y Hombre,
elige tres fotos nuevas de una sola cuenta del banco correspondiente y añade
como cuarta imagen el cierre limpio de ParkEz del perfil elegido. Entrega el
hook, dos consejos y la promoción de ParkEz como cuatro mensajes independientes;
ningún texto se incrusta en las fotos. Los packs de copy rotan y no repiten la
misma variante en dos ejecuciones consecutivas del mismo perfil. El hook original
permanece fijo para Mujer y Hombre; solo varían los consejos y la promoción.
Después del álbum, el bot permite pedir otra foto distinta de la misma cuenta,
pasar a otra cuenta o terminar.

La opción **mode3** comparte el pool y el historial de fotos usadas de los
tipos 1 y 2 de Dropradar (`accounts.txt`). Elige tres fotos nuevas con persona
visible de una sola cuenta y termina con `assets/fixed/parkez_male.png`, igual
que Hombre. Las cuatro imágenes se entregan limpias. El hook fijo
«Los 3 trucos que nadie te cuenta cuando te sacas el carnet» y los tres textos
literales de referencia (velocímetro/GPS, radares y ParkEz) se envían en cuatro
mensajes independientes. También se envían un título y una descripción como
dos mensajes separados: hay 15 parejas sobre esos temas en una cola propia,
sin repetir hasta completar el ciclo. La cola persiste tras reinicios y solo
avanza después de generar correctamente el carrusel; un fallo de generación
libera las fotos reservadas y no consume el copy. Conserva los botones para
pedir otra foto o pasar de cuenta. No altera los otros modos.

Nota editorial: el primer texto se conserva literalmente por petición del
usuario, pero su afirmación sobre que el velocímetro marca menos es incorrecta;
la velocidad indicada no debe ser inferior a la real según el
[Reglamento ONU n.º 39, apartado 5.4](https://www.boe.es/buscar/doc.php?id=DOUE-L-2025-81410).
Los títulos y descripciones nuevos no repiten esa afirmación.

La opción **Consejos** de `/createp` entrega un recopilatorio vertical de apps
y una segunda imagen limpia de R2, ambas en PNG y enviadas como documentos sin
compresión. Sigue la orientación de Tools: cada fila lleva el icono real de la
app a la izquierda, su nombre y una explicación de su utilidad al lado. Usa los
mismos cuatro iconos de `cartools/iconos/`, sin símbolos genéricos ni logos
inventados: RadarBot, Waze, Google Maps y ParkEz. ParkEz cierra el recopilatorio
en el paso 4, con su nombre destacado en azul.

Hay cuatro grupos de explicaciones rotativas sobre estas aplicaciones: uso
general, preparación de la ruta, organización con más margen y llegada/regreso
al coche. Cada grupo alterna entre tarjetas ilustradas y una lista editorial;
ambos diseños muestran siempre las cuatro apps, una vez cada una. Las
descripciones explican las mismas apps y funciones que aparecen en la imagen.

Antes del álbum se envían tres mensajes independientes: hook, título y
descripción con hashtags. Los hooks alternan entre:

- «Apps que te hacen más fácil el día a día con el coche»
- «Apps para preparar tus trayectos y buscar aparcamiento con más calma»

Hay veinte pares de título y descripción por grupo: ochenta títulos diferentes
en total. Se entrega un par por carrusel y no se repite dentro de un grupo hasta
agotar sus veinte variantes. Los identificadores se conservan para mantener la
posición de las colas al pasar de consejos genéricos a recopilatorio de apps.
Consejos, diseños, hooks, copy e imágenes tienen
colas persistentes independientes de Mujer, Hombre, Tools, mode3, Dropradar y
GoGraduate. No necesita cuentas de Instagram.

La foto adicional se toma de `R2_PARKEZ_ADVICE_IMAGE_PREFIX`. Si no se configura,
se usa `R2_CARTOOLS_IMAGE_PREFIX` (`cartools/` dentro de `R2_BUCKET`, no un bucket
nuevo). Recorre todas las fotos sin repetir antes de reiniciar, deduplica por
contenido y prioriza las nuevas subidas. Nunca consume la cola de Tools ni toma
fotos de `c/` o `4/` como sustitución de una carpeta vacía. Los errores de descarga,
renderizado, normalización o guardado del guion/job no consumen las selecciones.

El contenido evita prometer plazas libres o librarse de multas. Las funciones
de apps se contrastaron con la ayuda de
[avisos de RadarBot](https://help.radarbot.com/es/articles/13886047-06_alertas-y-avisos),
[viajes programados de Waze](https://support.google.com/waze/answer/6378906?hl=es-419),
[mapas sin conexión](https://support.google.com/maps/answer/6291838?hl=es)
y [ubicación del coche aparcado](https://support.google.com/maps/answer/7257797?hl=es),
además de [sitios favoritos de Google Maps](https://support.google.com/maps/answer/3184808?hl=es)
y [navegación por voz de Waze](https://support.google.com/waze/answer/10264825?hl=es).
Las recomendaciones de preparar el navegador y evitar manipular el móvil al
volante siguen los consejos de la
[DGT sobre distracciones](https://revista.dgt.es/es/reportajes/2017/07JULIO/0707-Distracciones-viaje-verano.shtml).

La opción **Apps iPhone** de `/createp` añade un estilo independiente del
recopilatorio de Consejos y de Tools. Entrega cinco PNG como documentos sin
compresión: hook → app rotativa → app rotativa → ParkEz → app rotativa. ParkEz
siempre ocupa la cuarta imagen contando el hook. Las otras tres aplicaciones
son distintas y recorren Notion, Claude, Waze, Mathway, ScreenZen y Fintonic
antes de repetir. Cada ficha reproduce un bloque blanco estilo App Store, con
el icono real a la izquierda, nombre, subtítulo y botón, y debajo su explicación
en cajas blancas redondeadas. Notion, Claude, Waze y Mathway conservan los textos
de las capturas; ScreenZen, Fintonic y ParkEz llevan explicaciones de sus funciones.

Los tres hooks proporcionados se alternan, respetando literalmente su texto.
Los hooks y las explicaciones de las apps utilizan una tipografía de peso medio,
sin negrita artificial; los nombres de las fichas mantienen su negrita.
También se envían hook, título y descripción en mensajes separados: cuarenta
variantes de título y descripción se adaptan a las apps que aparecen realmente
en ese carrusel. Las veinte nuevas incluyen nombres y usos de las apps
seleccionadas, con explicaciones variadas, sin reiniciar la cola anterior.
Los fondos se descargan únicamente de `apps/` dentro del bucket
existente `videos`, configurable con `R2_PARKEZ_APPS_IMAGE_PREFIX`; no se crea un
bucket independiente ni se toman fotos de Tools como alternativa. R2 representa
las carpetas mediante prefijos: basta con subir al menos cinco fondos a
`videos/apps/`. Cada entrega usa cinco fondos distintos, deduplicados por
contenido; las subidas nuevas tienen prioridad. Al agotarse el catálogo comienza
otro ciclo sin duplicar un fondo dentro del mismo carrusel.

Las cuatro colas de este estilo se guardan juntas en
`data/state/parkez_apps_queues.json` y solo avanzan después de generar las cinco
imágenes y guardar el guion y el registro del trabajo. Un fallo de descarga,
renderizado o guardado no las consume. No utiliza Instagram ni modifica ninguna
cola de los otros estilos. Las nuevas explicaciones se contrastaron con
[ScreenZen](https://screenzen.co/), [Fintonic](https://www.fintonic.com/es-ES/alertas/)
y [ParkEz en App Store](https://apps.apple.com/dk/app/parkez/id6799709478).

La opción **Tools** de `/createp` crea cinco slides dedicados a RadarBot,
ParkEz, Waze, Google Maps y miDGT, en ese orden. Cada uno lleva su icono y su texto
incrustado sobre el mismo fondo. La lámina de ParkEz usa `cartools/iconos/parkez_tools.png`.
Tools solo usa los 13 fondos seleccionados en
`app/car_tools.py`, manteniendo el orden elegido y una rotación propia que no
modifica la del Tipo 3 normal. Las cinco slides mantienen ese fondo y el
siguiente carrusel Tools avanza al siguiente de su rotación. El carrusel se
completa con una sexta imagen limpia obtenida del
prefijo R2 configurado por `R2_CARTOOLS_IMAGE_PREFIX` (`cartools` por defecto,
sin incluir el nombre de `R2_BUCKET`).
Antes del álbum, el bot envía tres mensajes separados: la frase «Apps que son
literalmente obligatorias si tiene coche», un título y una descripción con
hashtags. Hay 15 parejas de título y descripción relacionadas con las cinco
apps; recorren una cola propia antes de volver a empezar.
miDGT utiliza el logo facilitado en `cartools/iconos/midgt.png` y explica cómo
llevar el carnet en el móvil y consultar los puntos, funciones contrastadas con
la [DGT](https://www.dgt.es/nuestros-servicios/permisos-de-conducir/tus-puntos-y-tus-permisos/informacion-de-tus-permisos/).
Esta sexta imagen recorre todos los objetos una vez antes de reiniciar el ciclo,
sin eliminarlos del bucket y solo avanza cuando el carrusel termina de renderizar.
Cuando R2 incorpora imágenes que no estaban en el estado guardado, Tools mueve
todo ese bloque nuevo al principio. Después de consumirlo, la cola retoma la
primera imagen que quedaba pendiente. La subcarpeta `cartools/priority/`
identifica un lote para Tools cuando ParkEz Consejos usa el mismo prefijo.
Las posiciones de las tres colas persisten en
`DATA_DIR/state/cartools_background_queue.json` y
`DATA_DIR/state/cartools_image_queue.json` y
`DATA_DIR/state/cartools_social_copy_queue.json`, incluso tras reinicios o
redeploys.

El **Tipo 5** usa tres imágenes diferentes del prefijo R2 `tipo4/imagenstipo4`
y añade como cuarta imagen el cierre fijo de Dropradar. Los archivos de la
subcarpeta `priority/` salen primero, una vez cada uno. Si el lote deja huecos
en un carrusel, se completan con fotos del catálogo. Tras agotar el lote,
el bot vuelve a elegir las tres imágenes al azar de todo el prefijo. Las
cuatro se entregan limpias, sin texto ni iconos, mientras el bot manda por
separado el hook «Top negocios para jubilar a tus padres 🫡» y dos comparaciones
rotativas entre Trading (2/10 ❌), Clipping (4/10 ❌), Amazon FBA (3/10 ❌),
Print on demand (2/10 ❌) y Marketing de afiliados (6/10 🟡), con AI + Dropshipping
(10/10 ✅) fijo al final. Cada vídeo incluye dos negocios distintos. La rotación
avanza dos posiciones por vídeo y completa una vuelta en cinco vídeos, con la
misma frecuencia para los cinco negocios. Su posición se guarda en
`DATA_DIR/state/type5_business_queue.json`, compartida para español e inglés,
y solo avanza tras generar las imágenes correctamente.
Cada vídeo recibe un único título y una única descripción con hashtags, en
mensajes distintos, adaptados a los negocios elegidos y al idioma, rotando entre
doce parejas. Esta rotación de copy se guarda en
`DATA_DIR/state/type5_social_queue.json`. El consumo de fotos prioritarias se
guarda en `DATA_DIR/state/type5_priority_images.json` al terminar la generación.

Flujo recomendado: ejecuta **/download_pool** para poblar un lote de fotos aptas
en `data/state/media_pool.json`. El comando revisa cuentas una por una, descarga
las fotos válidas, respeta `used_media.json`, y pone cada cuenta revisada en
cooldown durante `ACCOUNT_COOLDOWN_DAYS`. Después, **/create** elige desde ese
pool local, rota cuentas para evitar favoritismo, y permite **Pasar cuenta** si
quieres forzar la siguiente cuenta disponible.

`/pool` muestra el total global y separa la disponibilidad de Tipo 1 para
hombres y mujeres. Una cuenta solo figura como viable para Tipo 1 cuando puede
formar la combinación completa: portada con persona, al menos cinco fotos con
persona y, como máximo, un paisaje sin persona.

### Textos para publicar

Cada formato elige sus textos para publicar del catálogo que le corresponde.
Los tipos con una cola de variantes siguen recorriendo sus títulos y
descripciones asociados. Las plantillas de vídeo R2 entregan la descripción y
hasta cinco hashtags de su catálogo, sin título.

Los títulos tienen un máximo de 90 caracteres, incluidos espacios y signos de
puntuación. Los títulos predefinidos que superan el límite se acortan por
palabras antes de enviarlos.

El tipo 3 de Dropradar excluye los fondos rosas, amarillo y salmón de su rotación
y conserva 16 fondos elegibles. Las colas antiguas descartan esos fondos
pendientes. El catálogo de imágenes y la rotación independiente de Tools
conservan sus assets.
El hook del tipo 3 vuelve a entregarse sin `✅` (retirado el 10 dic 2026).

### Colocacion de texto y rendimiento

El renderer detecta caras frontales y de perfil sobre una copia reducida de la
imagen, reserva una zona alrededor de cabeza/ojos y solo despues elige la zona
mas centrada y con menos ruido visual. Los hooks de los tipos 1 y 2 se entregan
como mensajes separados de sus imágenes limpias; los captions mantienen tarjeta
blanca. El layout se calcula una vez por slide y
se reutiliza durante todos sus frames.

Las metricas y fingerprints de las fotos quedan cacheadas en
`data/state/image_analysis_cache.json`. Los fondos decorativos del tipo 3 no se
analizan como retratos y el mismo canvas se reutiliza en sus seis slides. Los
videos plantilla usan `FFMPEG_PRESET=veryfast` por defecto y conservan en
`data/r2_downloads/template_cache` los originales ya descargados de R2, con una
poda LRU limitada a 8 archivos o 512 MB. El
carrusel IA usa por defecto `openai/gpt-image-2/edit` a traves de fal.ai. La
primera escena fija el personaje y el estilo; la segunda fija la habitacion; las
escenas restantes reutilizan esas referencias y generan hasta
`STORY_IMAGE_WORKERS=2` imagenes simultaneas. Los textos exactos se componen
despues para que el modelo no introduzca letras deformadas. En las seis escenas,
el texto sobre fondo blanco conserva la ampliación del 16 %. Su borde inferior
se coloca a 58 px del protagonista a resolución 1080×1920 (margen proporcional
en otras resoluciones), en vez de usar una altura fija para todas las escenas.
Después de aceptar las seis ilustraciones, `fal-ai/sam-3/image` segmenta a
las personas y mide el borde real de la silueta principal, incluido el pelo
castaño y las manos. Usa la misma `FAL_KEY`, con hasta dos tareas simultáneas.
Las coordenadas de la máscara quedan guardadas en cada PNG con origen
`segmentation`; los píxeles de la ilustración no cambian. Se conservan además
las protecciones locales de caras y ojos: una estimación de IA nunca las anula.
En las escenas segmentadas se descartan únicamente detecciones de cascadas
sobre superficies casi uniformes, comprobando el contraste antes de ecualizar
la imagen; las caras neuronales y las zonas con detalles siguen protegidas.
El refinado antiguo de color solo puede adelantar el límite, nunca bajarlo.

La composición mantiene el margen durante todo el acercamiento del vídeo y
en las fotos entregadas. Si el texto no cabe con una letra legible, se contiene
la escena completa sobre un fondo liso y se reserva espacio encima del
protagonista. Ese encuadre alternativo no lleva zoom: conserva el texto entero,
la separación y la imagen ya generada, sin otra petición de IA. La foto original
final no cambia. La segmentación se reintenta dos veces sobre la misma
imagen, sin regenerarla. Si no hay una máscara fiable, se detiene la entrega y
se conservan los originales generados. Sin `FAL_KEY`, se avisa antes de generar.
Esta comprobación añade seis peticiones SAM, aproximadamente 0,03 USD por
historia según la [tarifa del modelo](https://fal.ai/models/fal-ai/sam-3/image).
La revisión semántica conserva su guía temporal de coordenadas solo en la copia
que recibe el revisor, nunca en las imágenes entregadas.
Un revisor visual
barato valida cada escena y solo regenera las que no alcancen
`STORY_REVIEW_MIN_SCORE`: usa OpenAI si existe `OPENAI_API_KEY` y, si no, el
router visual de fal.ai con la misma `FAL_KEY`.

### Lotes y programacion diaria

`/batch [cantidad]` mete varias creaciones en una cola y mantiene el bot
disponible mientras se procesan. Se admiten entre 1 y 24 piezas; si se piden
mas de cinco, se repite el perfil de las cinco posiciones masculinas.

El primer lote de cinco es:

1. tipo 1 en espanol (hombre)
2. tipo 2 en espanol (hombre)
3. tipo 3 en ingles (hombre)
4. tipo 1 en espanol (hombre)
5. tipo 1 en ingles (hombre)

Cada posicion avanza por una secuencia adecuada a su idioma y genero. Los
hombres en espanol e ingles rotan por la misma secuencia:
`1 -> 2 -> 3 -> 1 -> 2 -> 3 -> IA -> herramientas`. Despues de herramientas,
el ciclo vuelve al tipo 1. El carril de mujeres queda temporalmente fuera de
los lotes. La historia IA usa una referencia de R2 y se genera en el idioma de
su carril, espanol o ingles. El paso actual, los horarios y el ultimo
resultado se guardan dentro de `DATA_DIR/state`, por lo que sobreviven a los
reinicios y redeploys. Solo se procesa un lote a la vez para no reutilizar
fotos ni compartir a la vez la sesion de Instagram.

Ejemplo para tener cinco piezas preparadas todos los dias para las 08:00 y las
17:00:

```text
/schedule 5 08:00 17:00
```

Comandos relacionados: `/schedule` muestra el estado, `/schedule off`
desactiva los horarios, `/batch 5` crea el siguiente lote ahora y
`/batch_reset` reinicia la rotacion. La zona horaria predeterminada es
`Europe/Madrid`, incluido el cambio de hora de verano; se puede cambiar con
`BATCH_TIMEZONE`. La preparacion empieza 120 minutos antes de cada objetivo
por defecto; ajusta `BATCH_PREPARATION_LEAD_MINUTES` si el proveedor IA tarda
mas o menos en tu despliegue. Si el bot arranca despues de la hora de inicio
pero aun esta dentro de esa ventana, recupera automaticamente el lote pendiente.

Los carruseles se entregan como un unico album de documentos de Telegram con
todas sus imagenes, tanto al ejecutar `/create` manualmente como en los lotes
programados. Las imagenes compuestas o redimensionadas se exportan como PNG sin
perdida; los recursos que ya se entregan intactos conservan su formato original.
Todos se envian como archivos para que Telegram preserve los bytes sin
recomprimirlos.

### Web para subir imagenes a R2

El proyecto incluye una web interna para subir imagenes al mismo bucket R2 que
usa el video plantilla. Sirve para cargar referencias o creatividades en una
carpeta/prefijo sin entrar manualmente en Cloudflare.

Variables principales:

| Variable | Default | Que hace |
|---|---|---|
| `UPLOAD_SITE_ENABLED` | `false` | si es `true`, arranca la web junto al bot |
| `UPLOAD_SITE_HOST` / `UPLOAD_SITE_PORT` | `0.0.0.0` / `8000` | host y puerto de escucha |
| `UPLOAD_SITE_USERNAME` / `UPLOAD_SITE_PASSWORD` | `admin` / vacio | auth basica; si la password queda vacia, no pide login |
| `UPLOAD_SITE_MAX_IMAGE_MB` | `20` | limite por imagen |
| `R2_IMAGE_PREFIX` | `imagenes/referencias` | carpeta R2 por defecto para las subidas |

Arranque junto al bot:

```bash
UPLOAD_SITE_ENABLED=true python -m app.main
```

Arranque standalone:

```bash
python -m app.upload_site
```

La web acepta JPG, PNG, WEBP, HEIC, HEIF y AVIF, permite subir varias imagenes
a la vez y lista las ultimas imagenes del prefijo seleccionado con preview.

### Borradores de TikTok

Opcional y apagado por defecto (`TIKTOK_DRAFTS_ENABLED=false`). Al activarlo,
el bot crea a las horas de `TIKTOK_DRAFT_TIMES` (08:00 y 17:00, zona
`BATCH_TIMEZONE`) una historia tipo 1 como las de los lotes automaticos y la
deja como **borrador** en la bandeja de una cuenta de TikTok. Tiene horario
propio: sale aunque `/schedule` este apagado, y si a esa hora hay un lote en
marcha espera a que termine. `/batch` y los videos sueltos no envian nada a
TikTok.

- Nunca publica: usa el modo "Upload" de la Content Posting API
  (`post_mode=MEDIA_UPLOAD`). El borrador se abre desde los avisos de la
  aplicacion de TikTok, se escribe el gancho en la primera foto y se publica a
  mano.
- En Telegram siguen llegando el gancho, el titulo y la descripcion. Si TikTok
  rechaza el envio, llega tambien el album completo con el motivo.
- Tope: `TIKTOK_DRAFTS_PER_DAY` (2). Cada hora se atiende una sola vez; si el
  bot se reinicia en la hora siguiente, la historia pendiente se envia al
  arrancar.
- Los avisos llegan al chat donde el propietario uso `/tiktok` por ultima vez.
- La historia extra gasta fotos del pool como cualquier otra tipo 1.

TikTok solo acepta fotos por direccion publica (JPEG, sin redirecciones), asi
que la web del bot las sirve en `/tiktok/media/<carpeta al azar>/NN.jpg`
durante `TIKTOK_MEDIA_RETENTION_DAYS` dias. Esas rutas y `/tiktok/callback`
no piden la contrasena de la web de subida; el resto de la web la sigue
pidiendo, y con `UPLOAD_SITE_ENABLED=false` solo responden las de TikTok.

Puesta en marcha (una vez):

1. Dar a la web del bot (puerto 8000) un dominio con https, por ejemplo en
   Coolify, y ponerlo en `TIKTOK_PUBLIC_BASE_URL`.
2. En developers.tiktok.com, en la aplicacion: anadir la plataforma Web, la
   direccion de retorno de Login Kit `https://<dominio>/tiktok/callback` y los
   permisos `user.info.basic` y `video.upload`.
3. En "URL properties" de la aplicacion, verificar el dominio (registro DNS) o
   el prefijo `https://<dominio>/tiktok/media/` (archivo de firma: su nombre y
   su contenido van en `TIKTOK_SIGNATURE_FILE_NAME` y
   `TIKTOK_SIGNATURE_FILE_CONTENT`, y el bot lo sirve en ese prefijo).
4. Poner `TIKTOK_CLIENT_KEY`, `TIKTOK_CLIENT_SECRET` y
   `TIKTOK_DRAFTS_ENABLED=true` en el servidor y reiniciar el bot.
5. En Telegram, el propietario envia `/tiktok` y abre el enlace en un
   navegador donde la cuenta de TikTok tenga la sesion iniciada. `/tiktok
   probar` envia una historia de prueba; `/tiktok desconectar` olvida la cuenta.

### Historias del generador de Videosaut

Las historias de TikTok pueden salir del generador tipo 1 de Videosaut
(repositorio privado: codigo, guiones y fotos no se copian aqui). Sus siete
fotos llevan ya el texto escrito.

1. Se empaqueta el repositorio privado en un `.zip` (carpetas `videosaut/` y
   `Dropradar-Carruseles/`) y se anota su huella SHA-256 en `APPROVED_PACKS`
   (`app/tipo1_pack.py`). Solo ese archivo exacto se puede instalar.
2. Con esa version del bot desplegada, el propietario envia el `.zip` al bot
   por Telegram (menos de 20 MB). Queda en `data/tipo1_pack/current`.
3. Desde entonces las historias de las horas de `TIKTOK_DRAFT_TIMES` y
   `/tiktok probar` salen de ese generador. Si falla, el bot lo avisa y no
   envia otro tipo de historia. `/tiktok` dice que generador esta en uso.

El generador rota series, guiones y fotos con su propio historial
(`data/tipo1_pack/runs/vuelta-NNN/`). Cuando agota sus combinaciones, el bot
empieza otra vuelta y avisa de que los carruseles se repiten. Para cambiar
guiones o fotos: paquete nuevo, huella nueva en el codigo, desplegar y enviar.

El permiso de la cuenta queda en `data/state/tiktok_drafts.json` (secreto, se
renueva solo; caduca si pasan 180 dias sin usarse).

## Salida

- `.mp4` enviado al chat (si supera 50MB, se avisa y se deja en disco)
- preview de texto en el chat
- `script.txt` enviado como documento
- archivos persistidos en `data/downloads/`,
  `data/outputs/users/<telegram_user_id>/<job_id>/` y
  `data/state/`

## Estado persistente

- `data/state/used_media.json` — reservas de imágenes (nunca se reutilizan)
- `data/state/media_pool.json` — pool precargado usado por `/create`
- `data/state/account_cooldowns.json` — cuentas ya revisadas y cooldown
- `data/state/recent_scripts.json` — última firma generada por (tipo, idioma)
- `data/state/script_history.json` — historial acotado de firmas
- `data/state/jobs_log.json` — histórico de jobs
- `data/state/type4_image_queue.json` — rotación de las imágenes limpias R2 del Tipo 4 - Consejos
- `data/state/type5_business_queue.json` — rotación de las parejas de negocios del Tipo 5
- `data/state/type5_social_queue.json` — rotación de los 12 títulos y descripciones del Tipo 5
- `data/state/cartools_background_queue.json` — rotación de los 13 fondos seleccionados de Tools
- `data/state/cartools_image_queue.json` — cola cíclica de la imagen R2 de `/createp` Tools
- `data/state/cartools_social_copy_queue.json` — rotación de los 15 títulos y descripciones de Tools
- `data/state/parkez_mode3_social_queue.json` — rotación independiente de los 15 títulos y descripciones de mode3
- `data/state/parkez_advice_queue.json` — rotación de los cuatro grupos de Consejos de ParkEz
- `data/state/parkez_advice_image_queue.json` — cola propia de su foto R2
- `data/state/parkez_advice_hook_queue.json` — rotación de los dos hooks de Consejos
- `data/state/parkez_advice_design_*_queue.json` — alternancia de diseño por grupo de consejos
- `data/state/parkez_advice_social_*_queue.json` — veinte títulos y descripciones por grupo
- `data/state/telegram_users.json` — usuarios autorizados y último acceso
- `data/state/.state.lock` — lock de `filelock` cross-proceso

## Varios usuarios de Telegram

El bot funciona en chats privados para evitar que una entrega quede visible en
un grupo. El primer usuario autorizado queda como propietario. Los demás pueden
consultar su ID con `/my_id`; el propietario gestiona el acceso con:

```text
/add_user 123456789
/remove_user 123456789
/users
```

Todos consumen el mismo pool global: una foto reservada por cualquier usuario
desaparece para los demás y no vuelve a utilizarse. Las referencias de R2 de la
Historia IA siguen la misma regla. Los jobs, rutas de salida e historial mostrado por
`/memory` quedan separados por usuario. `/sync`, `/download_pool`, `/schedule`
y `/batch_reset` son comandos exclusivos del propietario porque modifican el
estado compartido.

## Docker / Coolify / Hetzner

El bot guarda la memoria de fotos usadas en `DATA_DIR/state/used_media.json`.
En Docker el proyecto fija `DATA_DIR=/app/data` y el `Dockerfile` declara
`/app/data` como volumen. Si despliegas con `docker-compose.yml`, se crea el
volumen nombrado `bot_telegram_data` y la memoria sobrevive a redeploys.

En Coolify, usa preferiblemente el despliegue con `docker-compose.yml`, o
asegurate de crear un Persistent Storage en la app concreta del proyecto con:

```text
Mount path: /app/data
```

Todo lo que debe sobrevivir vive ahi: `state/used_media.json`,
`state/telegram_owner.json`, `state/telegram_users.json`, `state/jobs_log.json`,
`downloads/` y `outputs/`.
Tras desplegar, ejecuta `/memory`: debe mostrar `DATA_DIR: /app/data` y
`Persistent Storage: OK (/app/data montado)`. Si aparece `ERROR`, el storage
no esta montado en esa app de Coolify y el siguiente redeploy puede borrar la
memoria.

Para la Historia IA, `STORY_FAL_MODEL` controla el generador de historias
de forma independiente. Dejalo en `openai/gpt-image-2/edit`. Un `FAL_MODEL`
antiguo (por ejemplo, Flux Kontext) ya no puede degradar estas escenas. Al
arrancar, el log `Story AI settings` muestra el modelo que realmente se usara.

## Ejecutar

```bash
python -m app.main
```

## Comprobaciones rápidas

```bash
python -m compileall app tests
python -m pytest tests
```

## Que probar manualmente antes de producción

- Generar 4-5 videos seguidos del mismo tipo/idioma y confirmar que no se
  repiten (ni en hook ni en cuerpo).
- Verificar que el `.mp4` en Telegram pesa < 50 MB.
- Generar con una cuenta pequeña (< 20 posts) para ver si hay suficientes
  imágenes válidas tras el filtro.
- Probar una cuenta con 2FA para confirmar que el session file funciona.
- Revisar `script.txt`: slide 6 tipo 1 debe decir `Fuente: fixed` y el
  texto debe mencionar Dropradar; slide 4 tipo 2 idem para el consejo 3.
- En Linux/Docker, dejar una fuente en `assets/fonts/` antes de renderizar.

# Frosty Equipo: el agente del dueño y del personal

Lo que contesta Frosty cuando escribe alguien del equipo. Los pedidos de clientes, los webhooks,
la voz y los stickers están en [whatsapp-agent.md](whatsapp-agent.md).

## Carpetas

```
apps/whatsapp/
├── agente/                 todo lo que piensa
│   ├── turno.py            un mensaje de principio a fin: rol, hilo, modelo, descarte
│   ├── roles.py            quién es cliente y quién es equipo (por número firmado)
│   ├── studio.py           el grafo completo para `langgraph dev`
│   ├── tema.py, intencion.py, llm.py
│   ├── clientes/           tools de los pedidos
│   ├── equipo/
│   │   ├── grafo.py        memoria → recepción → áreas, y el pase entre ellas
│   │   ├── areas.py        qué áreas hay, con qué tools y para quién
│   │   ├── recepcion.py    a qué área va cada mensaje
│   │   ├── panel.py        el puente a la API de la web
│   │   ├── datos.py        consultas libres para lo que no tiene ruta
│   │   ├── base.py         los prompts del equipo
│   │   └── catalogo.py, contabilidad.py, sanidad.py    tools propias de cada tema
│   └── voz/                tonos, humor y palabras vetadas
├── canal/                  Kapso, archivos, cola de mensajes, reintentos, stickers
├── avisos/                 resúmenes del dueño y domicilios
└── tests/
```

## El grafo

```
portero ─► clientes
   └────► equipo:  memoria ─► recepcion ─► carta | ventas | cuentas | local | sanidad | ajustes
                                             └────────── pasar_a ──────────┘
```

- **Portero**: el rol lo decide el código por el número que escribe, nunca el modelo. Cada rol
  guarda su propio hilo. En producción el paso entre los dos lo hace `turno.run_turn`.
- **Memoria**: resume el hilo cuando se hace largo.
- **Recepción**: el modelo barato lee el mensaje y nombra un área. Si falla, sigue la anterior.
- **Áreas**: cada una es un agente con sus tools, sus reglas y sus rutas del panel. Todas son
  Frosty, comparten el hilo y la voz: quien escribe no nota el cambio.
- **`pasar_a`**: si falta algo de otra área, el especialista se lo pasa. "Apaga la malteada de
  oreo y anota 40 mil de internet" lo atienden dos y sale una sola respuesta. Un área que ya tuvo
  el mensaje no lo recibe de vuelta.

| Área | Qué hace | Quién |
|---|---|---|
| carta | productos, categorías, tamaños, precios, fotos, recetas y qué lleva cada cosa | dueño |
| ventas | ventas, finanzas, más vendidos, visitas, reseñas, chats y cualquier otra pregunta de datos (solo consulta) | dueño |
| cuentas | gastos, compras, insumos, stock, órdenes de compra | dueño y quien anota gastos |
| local | abrir, domicilios, pedidos de mesa, cobros, reservas, canciones | dueño |
| sanidad | temperaturas, limpieza, pendientes, capacitaciones | dueño y personal de sanidad |
| ajustes | stickers y tono | dueño |

### Por qué así

Con el panel adentro, un solo agente pasaba de 40 tools y 60 rutas. Anthropic mide que elegir la
tool empeora pasadas [las 30 a 50](https://platform.claude.com/docs/en/agents-and-tools/tool-use/tool-search-tool)
y recomienda [un solo bucle](https://claude.com/resources/articles/building-agents-when-to-fold-subagents-into-your-main-agent-loop)
salvo que pase eso o que las instrucciones se contradigan. De las formas de partirlo,
[LangChain](https://docs.langchain.com/oss/python/langchain/multi-agent) recomienda el pase de
mano cuando la misma persona conversa varios turnos; los subagentes sin memoria la perderían.

Comparado con las mismas 16 conversaciones y el modelo real (`test_equipo_con_el_modelo`,
diciembre de 2026, una corrida de cada uno):

| | Un agente con todo | Áreas |
|---|---|---|
| Casos bien | 16 de 16 | 16 de 16 |
| Tokens | 1.107.000 | 482.000 |
| Segundos por turno | 5,4 | 7,2 |

O sea: hoy no acierta más, gasta menos de la mitad de tokens y tarda unos dos segundos más, por la
recepción. Lo que se gana es que añadir cosas a un área no estorba a las demás.

### Si algo se cae a la mitad

Cada paso de un especialista queda guardado. Si el turno muere antes de contestar, el siguiente lo
recupera (`turno._retomar_hilo`): sabe qué alcanzó a hacer y no lo repite, y una tool que quedó sin
respuesta se marca como "no se sabe si quedó hecho". Además, un cambio del panel idéntico no se
ejecuta dos veces con el mismo mensaje, y en un reintento Frosty ve lo ya hecho antes de añadir algo. El hilo depende del permiso (`wa:equipo:`, `wa:cuentas:`,
`wa:sanidad:`), para que quitarlo cierre también lo que ya se había consultado.

## El panel por chat

`equipo/panel.py` no tiene una tool por botón: Frosty consulta (`panel_consultar`) o cambia
(`panel_hacer`) y el código llama a la **misma vista de la API** que usa la web, con la cuenta de
administrador que tenga ese celular (o la principal). Validaciones, permisos y efectos son los de
siempre.

- **Qué se abre**: solo lo que está en `OPERACIONES`, por área. Salió del uso real de la web en
  diciembre de 2026. Quedó fuera por no usarse: cambiar opciones y adiciones, reservas, gastos
  recurrentes, videos y juegos, tarjetas de temporada, generar imágenes y costeo. Consultar se
  abre más que cambiar.
- **Nunca**: cuentas, contraseñas, sesiones y los números autorizados.
- **Confirmación**: borrar, anular, marcar una orden como comprada o devolverla quedan pendientes, y
  solo se ejecutan con un "sí" que llegue en **otro** mensaje (30 minutos), que lea como tal un
  segundo modelo (`intencion.leer_confirmacion`). Un "no" la descarta. Un área no confirma lo que
  propuso otra.
- **Texto de afuera**: si Frosty leyó reseñas o chats en ese mensaje, cualquier cambio del panel
  pide confirmación, y el área que los lee no tiene con qué cambiar nada.
- **Registro**: cada cambio queda en `PanelAction` (admin de Django, solo lectura), con lo que
  había antes.

### Añadir algo

- **Una operación**: una línea en `OPERACIONES`, en su área. Los filtros y campos se leen de la
  vista; la nota es para lo que no se entienda solo. Si no tiene vuelta atrás y no es un DELETE,
  también en `CONFIRMAR`.
- **Un área**: una entrada en `areas.AREAS`, sus rutas y su texto en `base.prompt_del_area`. El
  grafo la conecta.
- **Una tool propia**: cuando haga falta validar más que la API o poder deshacer. Si escribe, va en
  `turno.MUTATING_TOOLS`, para que un turno descartado no la repita.

Las pruebas avisan si una ruta ya no existe, si una tool quedó sin área o si falta en
`MUTATING_TOOLS`.

## Contestar cualquier pregunta

El 1 de enero de 2027 el dueño preguntó qué granizados con alcohol había y Frosty no supo: su
buscador de la carta miraba solo nombres, y casi ningún producto dice en el nombre lo que lleva.
Dos tools de solo lectura cubren lo que no tiene una respuesta armada:

- **`ver_carta`** (carta, ventas y local): los productos, también los apagados, con descripción,
  precios, opciones e ingredientes de su receta. El modelo decide leyéndolos; si un producto no
  tiene descripción ni receta, no hay cómo saber qué lleva.
- **`consultar_datos`** (ventas, `equipo/datos.py`): el modelo arma la consulta con tabla, filtros,
  grupos y medidas, y el código la corre con el ORM. No es SQL: no puede escribir ni salirse de
  `TABLAS`, que lista campo por campo lo que se abre. Contraseñas, correos, cédulas, llaves y
  números autorizados no están. Se niega a sumar cuando el cruce contaría lo mismo varias veces.

Las preguntas de prueba están en `tests/preguntas.py`. Si una real falla, se añade ahí.

## Ver el grafo en LangGraph Studio

```bash
export DATABASE_URL=postgres://frostbyte:frostbyte@localhost:5434/frostbyte   # una base LOCAL
export ANTHROPIC_API_KEY=... OPENAI_API_KEY=...
uv run --with "langgraph-cli[inmem]" langgraph dev
```

Abre el navegador con Studio conectado a `127.0.0.1:2024` (pide iniciar sesión en LangSmith; las
trazas van apagadas en `langgraph.json`). Se escribe en `messages` y se ve por qué nodos pasa.

- Los dos agentes son los de producción, con sus tools de verdad: **lo que se pruebe cambia la
  base**. Por eso no arranca si `DATABASE_URL` no es local. Necesita las migraciones al día.
- No le escribe a nadie: al arrancar quita las claves de Kapso y de las notificaciones.
- En producción cada agente guarda su hilo; en Studio comparten uno, y el nodo `paso` le entrega el
  mensaje limpio al otro.
- Escribe como el primer dueño de la configuración de esa base, o como `FROSTY_STUDIO_CELULAR`.
  Con un número cualquiera se ve solo Clientes.
- La herramienta no está en `pyproject.toml` para que no llegue a producción.

## Pruebas

```bash
python manage.py test apps.whatsapp.tests.test_grafo apps.whatsapp.tests.test_panel apps.whatsapp.tests.test_preguntas
# Contra el modelo de verdad (cuesta plata): al tocar un prompt, un área o la recepción
PROBAR_FROSTY_CON_EL_MODELO=1 python manage.py test apps.whatsapp.tests.test_equipo_con_el_modelo
PROBAR_FROSTY_CON_EL_MODELO=1 python manage.py test apps.whatsapp.tests.test_preguntas_con_el_modelo
```

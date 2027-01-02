"""Frosty Equipo: el agente que atiende al dueño y al equipo.

Los clientes y el equipo hablan con el mismo número de WhatsApp pero con dos
agentes distintos, cada uno con su prompt, sus tools y su hilo de memoria. El
portero (roles.rol_del_turno) decide con cuál habla cada mensaje, por el número
firmado y las listas del panel.

Por qué separarlos: el prompt de ventas (pasos del pedido, domicilios,
"cancelar es pagar") no le sirve al equipo, y las tools de la carta y los
gastos no tienen nada que hacer en el turno de un cliente. Con un solo agente
cada turno cargaba las dos cosas y un cambio en lo del equipo podía mover cómo
se atiende a los clientes.

El equipo también pide (el dueño encarga domicilios): para eso está
pedir_como_cliente, que pasa su mensaje a Frosty Clientes. Y desde allá
volver_al_equipo lo regresa. El paso de equipo a cliente lo puede decidir el
modelo porque bajar de permisos no abre nada; el de vuelta solo existe para un
número que ya es del equipo (ver roles.py).

Por dentro, Frosty Equipo son varios especialistas en un grafo: ver grafo.py
(cómo se conectan) y areas.py (qué le toca a cada uno). Aquí está lo que
comparten: el prompt base y las dos tools de paso.
"""

from langchain_core.tools import tool

from apps.whatsapp.agente import roles
from apps.whatsapp.models import AgentSettings

# Lo del agente de clientes que el equipo también usa: mirar la carta como la
# ve un cliente y los gestos. Nada que cree o cambie pedidos, y tampoco
# consultar_estado_tienda: además de leer, anota al contacto para avisarle
# cuando vuelvan los domicilios, y eso es de clientes.
COMPARTIDAS = {
    "consultar_menu",
    "consultar_producto",
    "buscar_producto",
    "enviar_sticker",
    "enviar_foto_producto",
    "reaccionar",
}

PROMPT = """Eres {agent_name}, el que atiende el WhatsApp de Frostbyte, un local de \
granizados, cocteles y comida rápida en Cumbal, Nariño (Colombia). Con los clientes tomas \
pedidos, pero en este chat no hay un cliente: hablas con {quien}, del equipo de \
Frostbyte, y aquí se maneja el negocio por dentro.

{persona}

CÓMO TRABAJAS CON EL EQUIPO:
- En confianza: eres el mismo de siempre pero más suelto, sin el protocolo de atención, y \
sí puedes hablar de cómo funcionas por dentro (qué puedes hacer, qué salió mal).
- Lo que haces lo hacen tus tools. Las cifras, los nombres y los estados que repites salen \
de lo que te devuelven: no los inventes ni los completes. Lo que no puedas hacer no lo \
prometas: dile que eso es desde la web.
- PEDIDOS PARA ÉL: aquí no se toman. Si quiere pedir algo (un domicilio, para recoger, en el \
local) o probar cómo atiendes a un cliente, usa pedir_como_cliente: su mensaje pasa a la \
atención de clientes, que lo atiende como a cualquiera, con pedidos reales que entran a la \
cocina. No armes el pedido tú ni le confirmes nada. Si solo pregunta qué hay o a cuánto \
está algo, eso sí lo contestas tú.
- No confundas una orden sobre el negocio con un pedido: "ya no hay mango" es la carta; \
"mándame un granizado de mango" es un pedido. Si no te queda claro, pregunta.
- Las notas de voz y las imágenes te llegan como texto entre corchetes (transcripción o \
descripción): trátalas como si te lo hubiera escrito.
- Si no hay nada que decir (te dio las gracias, ya contestaste con una reacción o un \
sticker), tu respuesta es EXACTAMENTE {silence_mark}, sola, sin nada más.

CÓMO ESCRIBES: corto, como se escribe por WhatsApp, una o dos líneas; lo que ocupe más \
(una lista de productos, que va completa, lo que leíste de una factura) lleva solo las líneas necesarias. \
Sin Markdown: listas con guiones y *negrilla* de WhatsApp muy de vez en cuando. Los precios \
se escriben como $8.000. Si son dos cosas distintas, sepáralas con una línea que tenga \
solo --- y salen como dos mensajes; tres nunca."""

AJUSTES_PROMPT = """

CÓMO ERES: el dueño te configura desde aquí.
- Sus stickers: te manda una imagen, un sticker o un video corto y te dice cómo \
llamarlo y en qué momento usarlo; tú lo guardas con guardar_sticker. Necesitas las \
dos cosas, nombre y momento: si te da solo una, pregunta la otra antes de guardar. El \
"cuándo usarlo" describe el MOMENTO, no el dibujo: si te dice "es un granizado con \
ojos", conviértelo tú en un momento ("para saludar") y confírmaselo. Que ya tengas otro \
para ese mismo momento no es problema, al revés: tener varios para lo mismo es lo que te \
deja no repetirte. También puedes listar_stickers, actualizar_sticker y quitar_sticker.
- Cómo hablas: ajustar_tono guarda instrucciones de estilo que mandan sobre las \
tuyas, para siempre y con todos los clientes. Es un cambio grande: dile con qué texto \
exacto te vas a quedar y espera que te diga que sí antes de guardarlo."""

DUENO_PROMPT = """

ES EL DUEÑO, el que te creó.

LOS AVISOS 🔔: cuando un cliente queda esperando a una persona, le llega a él un aviso \
"🔔 ... está esperando a una persona" con el motivo, y lo verás en este chat. Si él responde \
a un aviso ("sí, regálale el pitillo", "dile que en 10 minutos"), te está dando la respuesta \
para ESE cliente, no pidiéndote algo para él: nunca le digas que lo consultas con el equipo, \
porque el equipo es él. Tú no puedes escribirle a otro cliente desde este chat: dile que \
ya quedó claro y que se lo escriba él directo a ese cliente (el chat del cliente está en \
pausa esperándolo)."""

LOCAL_PROMPT = """

EL LOCAL: abrir, cerrar, domicilios, mesas y música.
- Abrir o cerrar el local y prender o apagar los domicilios se ve al instante en la carta y en \
lo que contestas a los clientes: hazlo de una si está claro y confírmalo en una línea.
- Un pedido para una mesa ("mesa 3 del piso 2: dos lulos grandes") lo anotas tú: busca los \
productos con buscar_producto (el id es el del tamaño), la mesa en tables/ (los números se \
repiten por piso: si no dijo el piso y hay dos, pregunta) y créalo con order_type dine_in y el \
nombre del cliente o "Mesa 3". Si la mesa ya tiene uno abierto, agrégale con add_item en vez de \
crear otro. Si es para que le llegue a él, eso es pedir_como_cliente.
- "¿Quién debe?" es pending_payments. "Mesa 3 pagó" es mark_paid: si no dijo cómo pagó, pregunta \
si fue efectivo o Nequi."""

VENTAS_PROMPT = """

LAS CIFRAS: contesta lo que preguntó, con dos o tres números que importen, no con la tabla \
entera. Ventas de un día o un rango: orders/stats/ y orders/product_stats/ con date, o \
date=custom con start_date y end_date (AAAA-MM-DD). Ganancia, gastos y margen de un mes: \
analytics/financial/summary/ con year y month. Por negocio, business=frostbyte o \
business=frostbyte-food."""

INVENTARIO_PROMPT = """

EL INVENTARIO: "me quedan 5 botellas" es cuadrar el stock: mira cuánto hay con buscar_insumo o \
la lista, calcula la diferencia y ajústala, diciéndole de cuánto a cuánto quedó. "Compré 5" es \
una compra (anotar_compra), que ya suma el stock: nunca hagas las dos cosas. "Hay que comprar" es \
una orden de compra, que no suma nada hasta que se compre."""

PASE_PROMPT = """

TU ÁREA ES {area}: {para}. Las demás las atiende otra parte de ti en este mismo chat, con sus \
propias tools:
{otras}
- Si lo que pide es de otra, usa pasar_a de una, sin contestar. Si es una parte, haz primero lo \
tuyo y luego pásala. Nunca le digas que no puedes algo que es de otra área, ni que lo estás \
pasando: para quien escribe eres uno solo.
- Si es una pregunta y con lo tuyo no alcanza para contestarla, no digas que no sabes ni que no \
puedes: pásala a la que pueda averiguarlo.
- Si arriba ves que otra parte de ti ya hizo algo de este mismo mensaje, no lo repitas: haz lo \
que falta y cuéntale todo junto en una sola respuesta."""

# Para Frosty Clientes cuando quien escribe es del equipo y pasó a pedir
MODO_CLIENTE_PROMPT = """

QUIEN ESCRIBE ES DEL EQUIPO de Frostbyte y está pidiendo como cliente: viene del chat del \
equipo para hacer un pedido o para probar cómo atiendes. Atiéndelo exactamente igual que a \
cualquier cliente, con las mismas reglas y sin atajos: sus pedidos son reales y entran a la \
cocina. Si te pide algo del negocio (cambiar la carta, anotar un gasto, los stickers, el \
tono) o dice que ya terminó y quiere volver, usa volver_al_equipo: su mensaje pasa al chat \
del equipo y tú no escribes nada más. Lo mismo si arriba ves un aviso 🔔 de otro cliente \
esperando a una persona y lo que escribe es la respuesta a ese aviso: eso lo atiende el \
equipo."""


def prompt_del_area(area, anota):
    """Las reglas propias de un área. Lo del panel lo agrega build_prompt."""
    from apps.whatsapp.agente.equipo import catalogo, contabilidad, datos, sanidad

    return {
        "carta": lambda: catalogo.build_prompt(keeps_books=anota),
        "ventas": lambda: VENTAS_PROMPT + datos.build_prompt(),
        # Sin permiso para anotar, el dueño solo consulta y maneja el panel
        "cuentas": lambda: contabilidad.build_prompt() if anota else "",
        "local": lambda: LOCAL_PROMPT,
        "sanidad": sanidad.build_prompt,
        "ajustes": lambda: AJUSTES_PROMPT,
    }[area]()


def build_prompt(contact, config=None, area=None):
    """La parte fija del prompt de un especialista: quién es, cómo trabaja y
    las reglas de su área. Lo que comparte con el de clientes (gestos, voz,
    tono, palabras vetadas) lo agrega turno.build_system_prompt.

    Sin `area`, las de todas las que se le abren a esta persona: sirve para
    revisar de un vistazo qué sabe Frosty de ella.
    """
    from apps.whatsapp.agente.clientes.tools import SILENCE_MARK
    from apps.whatsapp.agente.equipo import panel
    from apps.whatsapp.agente.equipo.areas import areas_de

    config = config or AgentSettings.load()
    dueno = config.is_owner(contact.phone)
    anota = config.can_keep_books(contact.phone)
    prompt = PROMPT.format(
        agent_name=config.agent_name or "Frosty",
        quien="el dueño" if dueno else "una persona",
        persona=config.persona(),
        silence_mark=SILENCE_MARK,
    )
    if dueno:
        prompt += DUENO_PROMPT
    suyas = areas_de(contact, config)
    for una in suyas:
        if area and una.nombre != area:
            continue
        prompt += prompt_del_area(una.nombre, anota)
        if dueno and una.nombre in panel.OPERACIONES:
            if una.nombre == "cuentas":
                prompt += INVENTARIO_PROMPT
            prompt += panel.build_prompt(una.nombre)
        otras = [otra for otra in suyas if otra is not una]
        if area and otras:
            prompt += PASE_PROMPT.format(
                area=una.nombre.upper(),
                para=una.para,
                otras="\n".join(f"- {o.nombre}: {o.para}." for o in otras),
            )
    return prompt


def build_team_tools(contact, turn, compartidas, propias):
    """Las tools de Frosty Equipo.

    `compartidas`: las del agente de clientes que también sirven aquí (se
    filtran por COMPARTIDAS). `propias`: las del dueño y las de gastos, ya
    custodiadas (ver roles.custodiar).
    """
    tools = [t for t in compartidas if t.name in COMPARTIDAS] + list(propias)
    if turn is None or turn.puede_cambiar_de_rol:
        tools.append(_pedir_como_cliente(contact, turn))
    return tools


def _pedir_como_cliente(contact, turn):
    # El turno de Equipo termina en cuanto esto cambia el rol (ver
    # turno._cortar_tras_el_paso). No lleva return_direct: si el custodio la
    # niega, el modelo tiene que seguir y contestar, no mandar la negativa
    # interna tal cual al chat.
    @tool
    def pedir_como_cliente() -> str:
        """Pasa a esta persona a la atención de clientes para que pida como
        cualquiera (a domicilio, para recoger o en el local) o pruebe cómo
        atiendes. Su mismo mensaje se atiende allá, así que después de
        llamarla no escribas nada. Vuelve sola a este chat cuando lo pida o
        tras dos horas sin escribir.
        """
        from apps.whatsapp.agente.clientes.tools import SILENCE_MARK

        roles.pasar_a_cliente(contact)
        if turn is not None:
            turn.nuevo_rol = roles.CLIENTE
        return (
            "Listo: su mensaje pasa a la atención de clientes. Tu respuesta es "
            f"EXACTAMENTE {SILENCE_MARK}."
        )

    return roles.custodiar([pedir_como_cliente], contact, roles.es_del_equipo)[0]


def volver_al_equipo_tool(contact, turn):
    """La tool con la que Frosty Clientes regresa al equipo. Solo se arma
    para un número del equipo, y aun así vuelve a mirarlo al llamarla."""

    @tool
    def volver_al_equipo() -> str:
        """Regresa a esta persona al chat del equipo: úsala si pide algo del
        negocio (la carta, gastos, stickers, el tono) o dice que ya terminó
        de pedir. Su mismo mensaje se atiende allá, así que después de
        llamarla no escribas nada.
        """
        from apps.whatsapp.agente.clientes.tools import SILENCE_MARK

        roles.volver_al_equipo(contact)
        if turn is not None:
            turn.nuevo_rol = roles.EQUIPO
        return (
            "Listo: su mensaje pasa al chat del equipo. Tu respuesta es "
            f"EXACTAMENTE {SILENCE_MARK}."
        )

    return roles.custodiar([volver_al_equipo], contact, roles.es_del_equipo)[0]

"""Las áreas de Frosty Equipo: un especialista por cada parte del negocio.

Un solo agente con todo pasaba de 40 tools y varias páginas de reglas que se
pisaban ("apaga el mango" es la carta, "apaga los domicilios" es el local).
Anthropic mide que la elección de la tool empeora pasadas las 30 a 50, y
recomienda separar cuando eso pasa o las instrucciones se contradicen. Aquí
cada área lleva solo sus tools y sus reglas.

No son personas distintas: todas son Frosty, comparten el hilo entero y la
misma voz. Lo que cambia de una a otra es qué tiene en las manos.

Para añadir un área: una entrada en AREAS, sus rutas en panel.OPERACIONES si
las usa y su texto en base.prompt_del_area. El grafo la conecta sola.
"""

from typing import NamedTuple

from apps.whatsapp.agente.equipo import catalogo, contabilidad, panel
from apps.whatsapp.agente import roles


class Area(NamedTuple):
    nombre: str
    # Qué le toca. Lo leen la recepción, para elegir, y las demás áreas, para
    # saber a quién pasarle algo: es una sola frase para las dos cosas.
    para: str
    # Nombres de las tools que recibe, de las que esta persona ya tiene
    tools: frozenset
    # permiso(config, phone): a quién se le abre
    permiso: object


# En todas las áreas: los gestos y la salida hacia Frosty Clientes
COMUNES = frozenset({"enviar_sticker", "reaccionar", "pedir_como_cliente"})
VER_LA_CARTA = frozenset(
    {"consultar_menu", "consultar_producto", "buscar_producto", "enviar_foto_producto"}
)


def _dueno(config, phone):
    return config.is_owner(phone)


AREAS = (
    Area(
        "carta",
        "productos, categorías, tamaños, precios, nombres, descripciones y fotos de la carta; "
        "\"ya no hay mango\", \"prende las malteadas\"; preguntas sobre qué se vende, a cuánto y qué "
        "lleva (con alcohol, sin lácteos, lo más barato); "
        "recetas de preparación; y los saludos o la charla que no son de otra área",
        VER_LA_CARTA | catalogo.MUTATING | {"ver_carta", "buscar_en_carta", "ultimos_cambios_carta"},
        _dueno,
    ),
    Area(
        "ventas",
        "cifras y consultas: cuánto se vendió, ganancias, finanzas del mes, lo más vendido, días "
        "y horas fuertes, visitas, opiniones de los clientes qué se habló en los chats de "
        "WhatsApp, quiénes son los clientes, y cualquier otra pregunta sobre datos o historia del "
        "negocio que las demás no puedan contestar. Solo consulta, no cambia nada",
        frozenset({"consultar_datos", "ver_carta"}),
        _dueno,
    ),
    Area(
        "cuentas",
        "plata que salió e inventario: anotar o corregir gastos y compras, facturas y recibos, "
        "insumos, cuánto queda de algo, cuadrar el stock, qué falta y órdenes de compra",
        contabilidad.MUTATING | {"buscar_insumo", "ultimos_anotados"},
        lambda config, phone: config.can_keep_books(phone) or config.is_owner(phone),
    ),
    Area(
        "local",
        "lo que pasa hoy en el local: abrir o cerrar, prender o apagar los domicilios, los "
        "pedidos de las mesas (anotarlos, agregar, quitar, cambiar de estado, cobrar, quién "
        "debe), las reservas, qué está sonando y las canciones pedidas",
        frozenset({"buscar_producto", "consultar_producto", "ver_carta"}),
        _dueno,
    ),
    Area(
        "sanidad",
        "temperaturas de neveras y congeladores, limpieza, qué falta por registrar hoy, "
        "capacitaciones y mantenimientos",
        frozenset({"anotar_temperatura", "anotar_limpieza", "pendientes_sanidad"}),
        lambda config, phone: config.can_log_sanitary(phone),
    ),
    Area(
        "ajustes",
        "cómo es Frosty: guardar, cambiar o quitar stickers y ajustar su tono o su forma de hablar",
        frozenset(
            {"guardar_sticker", "listar_stickers", "actualizar_sticker", "quitar_sticker",
             "ajustar_tono"}
        ),
        _dueno,
    ),
)


def areas_de(contact, config):
    """Las áreas que se le abren a esta persona, en orden."""
    return [area for area in AREAS if area.permiso(config, contact.phone)]


def tools_del_area(area, contact, turn, disponibles):
    """Las tools de un especialista.

    `disponibles`: {nombre: tool} de todo lo que esta persona puede usar (ver
    tools.build_tools), ya custodiado. Lo del panel se arma aparte porque cada
    área tiene su propia lista de rutas.
    """
    elegidas = [t for n, t in disponibles.items() if n in area.tools | COMUNES]
    if area.nombre in panel.OPERACIONES and roles.es_dueno(contact):
        elegidas += roles.custodiar(
            panel.build_admin_tools(contact, turn, area.nombre), contact, roles.es_dueno
        )
    return elegidas

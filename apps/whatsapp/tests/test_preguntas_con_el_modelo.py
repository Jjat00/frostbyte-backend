"""Las preguntas del dueño contra el modelo de verdad (ver preguntas.py).

Cada una va en un chat aparte, sin decirle a Frosty de dónde sacar el dato, y
se mira que la respuesta lo traiga. Llama al modelo y cuesta plata: se corre a
mano al tocar un prompt, un área o una tool de consulta.

    PROBAR_FROSTY_CON_EL_MODELO=1 ANTHROPIC_API_KEY=... OPENAI_API_KEY=... \\
        python manage.py test apps.whatsapp.tests.test_preguntas_con_el_modelo

Con PREGUNTA="alcohol" corre solo las que traen esa palabra.
"""

import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from django.test import TransactionTestCase
from langgraph.checkpoint.memory import InMemorySaver

from apps.search import normalize_text
from apps.whatsapp.agente import turno
from apps.whatsapp.models import AgentSettings, WhatsAppContact
from apps.whatsapp.tests.preguntas import preguntas, sembrar

# Lo que en la consulta es un código y en la respuesta va en palabras
SOLO_EN_LA_CONSULTA = ('"is_open"', '"customer_ordering_enabled"', "cancelled", "APAGADO", "whatsapp")


@unittest.skipUnless(
    os.environ.get("PROBAR_FROSTY_CON_EL_MODELO") == "1", "Llama al modelo: se corre a mano"
)
class PreguntasConElModeloTests(TransactionTestCase):
    def test_contesta_lo_que_le_pregunten(self):
        self.enterContext(patch.object(turno, "get_checkpointer", return_value=InMemorySaver()))
        sembrar()
        filtro = normalize_text(os.environ.get("PREGUNTA", ""))
        lista = [p for p in preguntas() if filtro in normalize_text(p.texto)]
        phones = [f"57317{i:07d}" for i in range(len(lista))]

        def preguntar(phone, pregunta):
            from django.db import connection

            try:
                contact = WhatsAppContact.objects.create(phone=phone, customer_name="Jaime")
                hecho = turno.run_turn(contact, pregunta.texto)
                tools = [
                    t["name"] for m in hecho.added for t in getattr(m, "tool_calls", None) or []
                ]
                return " / ".join(hecho.replies), tools
            except Exception as error:
                return f"ERROR {error!r}"[:600], []
            finally:
                connection.close()

        # Cada pregunta va desde un número distinto, y todos son el dueño
        with (
            patch.object(AgentSettings, "is_owner", lambda config, quien: True),
            ThreadPoolExecutor(6) as pool,
        ):
            salidas = list(pool.map(preguntar, phones, lista))

        bien = 0
        for pregunta, (respuesta, tools) in zip(lista, salidas):
            plano = normalize_text(respuesta)
            faltan = [
                d for d in pregunta.dice
                if not d.startswith(SOLO_EN_LA_CONSULTA) and normalize_text(d) not in plano
            ]
            sobran = [d for d in pregunta.responde_sin if normalize_text(d) in plano]
            ok = not (faltan or sobran or respuesta.startswith("ERROR") or not respuesta)
            bien += ok
            print(
                f"\n[{'BIEN' if ok else 'MAL'}] {pregunta.texto}\n  tools:  {', '.join(tools) or '-'}"
                f"\n  frosty: {respuesta}"
            )
            with self.subTest(pregunta=pregunta.texto):
                self.assertTrue(ok, f"faltan {faltan}, sobran {sobran}: {respuesta}")
        print(f"\nTOTAL {bien}/{len(lista)}")

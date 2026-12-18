"""Modelos de imagen que ofrece el generador de fotos de producto.

Un solo lugar para los IDs: el serializer, la tarea y las integraciones leen de
aquí. Vigentes a 2026-12:

- gpt-image-2.6-sunburst: OpenAI, trabajo detallado y edición (por defecto).
- gpt-image-2.6-flare: OpenAI, iteración rápida.
- gemini-nano-banana-3: Google, Nano Banana 3, el más reciente.
- gemini-3-pro-image: Google, Nano Banana Pro, piezas profesionales.

Los IDs apagados se traducen a su reemplazo para que una pestaña con el front
viejo o "regenerar" sobre una generación antigua no fallen.
"""

DEFAULT_MODEL = 'gpt-image-2.6-sunburst'

OPENAI_MODELS = {
    'gpt-image-2.6-sunburst': 'GPT Image 2.6 Sunburst',
    'gpt-image-2.6-flare': 'GPT Image 2.6 Flare',
}

GEMINI_MODELS = {
    'gemini-nano-banana-3': 'Nano Banana 3',
    'gemini-3-pro-image': 'Nano Banana Pro',
}

MODEL_CHOICES = [*OPENAI_MODELS.items(), *GEMINI_MODELS.items()]

# Apagados o deprecados -> reemplazo vigente.
# OpenAI: gpt-image-1.5 apagado el 2026-12-01; gpt-image-2 se apaga el 2027-02-10.
# Google: los -preview se apagaron el 2026-06-25.
LEGACY_MODELS = {
    'gpt-image-1.5': 'gpt-image-2.6-sunburst',
    'gpt-image-2': 'gpt-image-2.6-sunburst',
    'gemini-3-pro-image-preview': 'gemini-3-pro-image',
    'gemini-3.1-flash-image-preview': 'gemini-nano-banana-3',
}


def resolve_model(model_name: str | None) -> str:
    """Devuelve un ID vigente: el mismo, su reemplazo o el modelo por defecto."""
    if not model_name:
        return DEFAULT_MODEL
    model_name = LEGACY_MODELS.get(model_name, model_name)
    if model_name in OPENAI_MODELS or model_name in GEMINI_MODELS:
        return model_name
    return DEFAULT_MODEL

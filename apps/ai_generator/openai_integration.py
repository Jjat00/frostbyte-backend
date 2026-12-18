import base64
import os
from openai import BadRequestError, OpenAI
from typing import Optional, Dict
from django.conf import settings
import logging

from .image_models import DEFAULT_MODEL, OPENAI_MODELS

logger = logging.getLogger(__name__)

_MODULE_DIR = os.path.dirname(os.path.abspath(__file__))
BRAND_BACKGROUND_PATH = os.path.join(_MODULE_DIR, 'assets', 'fondo_frostbyte.png')


class OpenAIImageGenerator:
    """Generador de imágenes profesionales usando los modelos GPT Image de OpenAI"""

    def __init__(self, model: Optional[str] = None):
        self.client = OpenAI(api_key=settings.OPENAI_API_KEY)
        resolved = model or DEFAULT_MODEL
        if resolved not in OPENAI_MODELS:
            logger.warning(
                f"Modelo OpenAI '{resolved}' no reconocido; usando {DEFAULT_MODEL}"
            )
            resolved = DEFAULT_MODEL
        self.model = resolved

    def build_prompt(
        self,
        user_prompt: str,
        has_reference: bool,
        transparent_background: bool,
        has_brand_background: bool = False,
    ) -> str:
        """Construye prompt para edición profesional de imágenes de menú"""

        if has_reference:
            # Prompt enfocado en aplicar el estilo de la referencia SIN cambiar colores del producto
            prompt = """Transform the FIRST image (product) using the visual STYLE of the SECOND image (reference).

APPLY from reference image (STYLE ONLY):
- Lighting effects (glows, neon rings, highlights)
- Visual atmosphere (sparkles, particles, splashes)
- Dynamic energy and dramatic presentation
- Background effects and mood

STRICTLY PRESERVE from original product (DO NOT CHANGE):
- Original product COLORS (keep green if green, keep red if red, etc.)
- Product shape, labels, text, logos EXACTLY as shown
- All text must remain readable and unchanged

IMPORTANT: Do NOT copy the reference product's colors onto the original product. Only copy the STYLE and EFFECTS.

"""
        else:
            # Prompt sin referencia - solo mejorar
            prompt = """Transform this product photo into a premium, professional menu-quality image.

Enhance:
- Lighting to make product look appetizing
- Textures and details
- Overall professional quality

Preserve:
- Product identity, labels, text, logos exactly as shown

"""

        if transparent_background:
            prompt += "BACKGROUND: Transparent/removed - clean edges around product.\n"
        elif has_brand_background:
            bg_index = "THIRD" if has_reference else "SECOND"
            prompt += (
                f"BACKGROUND: Use the {bg_index} image as the Frostbyte brand "
                "backdrop. Compose this as a professional product photograph "
                "shot with a 50mm lens at f/2.8:\n"
                "- Place the product centered and sharply in focus\n"
                "- Apply a natural depth-of-field blur (bokeh) to the brand "
                "backdrop so the product pops while the backdrop stays "
                "recognizable as Frostbyte\n"
                "- Match the product lighting to the backdrop ambient light "
                "(color temperature, highlights, soft shadows under the "
                "product)\n"
                "- Preserve the backdrop's Frostbyte branding, colors, and "
                "overall composition; do not replace or distort it\n"
                "- Add a subtle contact shadow under the product so it looks "
                "physically placed, not pasted\n"
            )
        else:
            prompt += "BACKGROUND: Professional, elegant, complementing the product.\n"

        if user_prompt:
            prompt += f"\nAdditional instructions: {user_prompt}"

        return prompt

    def generate_professional_menu_image(
        self,
        original_image_path: str,
        reference_image_path: Optional[str] = None,
        user_prompt: str = "",
        transparent_background: bool = True,
    ) -> Dict:
        """Genera imagen profesional usando OpenAI images.edit"""

        # Usar el fondo de marca Frostbyte cuando no se pide transparencia
        use_brand_background = (
            not transparent_background
            and os.path.exists(BRAND_BACKGROUND_PATH)
        )

        full_prompt = self.build_prompt(
            user_prompt=user_prompt,
            has_reference=reference_image_path is not None,
            transparent_background=transparent_background,
            has_brand_background=use_brand_background,
        )

        logger.info(f"Generating image with {self.model}")

        image_paths = [original_image_path]
        if reference_image_path:
            image_paths.append(reference_image_path)
        if use_brand_background:
            image_paths.append(BRAND_BACKGROUND_PATH)

        background = "transparent" if transparent_background else "auto"
        try:
            response = self._edit(image_paths, full_prompt, background)
        except BadRequestError as e:
            # Si el modelo no acepta fondo transparente, se genera con fondo
            # normal y se recorta con rembg, como en Gemini.
            if background != "transparent" or "background" not in str(e).lower():
                raise
            logger.warning(
                f"{self.model} rechazó background=transparent ({e}); "
                "se genera con fondo normal y se recorta con rembg"
            )
            response = self._edit(image_paths, full_prompt, "auto")
            image_data = base64.b64decode(response.data[0].b64_json)
            return {'image_data': self._remove_background(image_data)}

        image_b64 = response.data[0].b64_json
        image_data = base64.b64decode(image_b64)

        # El API de OpenAI ya maneja transparencia con background="transparent"
        # NO aplicamos post-procesado que borra píxeles blancos (dañaba texto blanco)

        return {'image_data': image_data}

    def _edit(self, image_paths, prompt: str, background: str):
        files = [open(path, "rb") for path in image_paths]
        try:
            return self.client.images.edit(
                model=self.model,
                image=files,
                prompt=prompt,
                size="1024x1024",
                quality="high",
                background=background,
                output_format="png",
                n=1,
            )
        finally:
            for f in files:
                f.close()

    def _remove_background(self, image_data: bytes) -> bytes:
        """Remueve el fondo de la imagen usando rembg (IA local)."""
        try:
            from rembg import remove
            return remove(image_data)
        except ImportError:
            logger.warning("rembg not installed, skipping background removal")
            return image_data
        except Exception as e:
            logger.warning(f"Background removal failed: {e}")
            return image_data

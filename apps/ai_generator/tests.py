import base64
from unittest.mock import MagicMock, patch

import httpx
from django.test import SimpleTestCase, override_settings
from openai import BadRequestError

from .image_models import DEFAULT_MODEL, resolve_model
from .openai_integration import OpenAIImageGenerator
from .serializers import AIImageGenerationCreateSerializer
from .tasks import _get_generator


class ModelosVigentesTests(SimpleTestCase):
    def test_ids_apagados_pasan_a_su_reemplazo(self):
        self.assertEqual(resolve_model('gpt-image-1.5'), 'gpt-image-2.6-sunburst')
        self.assertEqual(resolve_model('gpt-image-2'), 'gpt-image-2.6-sunburst')
        self.assertEqual(resolve_model('gemini-3-pro-image-preview'), 'gemini-3-pro-image')
        self.assertEqual(resolve_model('gemini-3.1-flash-image-preview'), 'gemini-nano-banana-3')

    def test_vacio_o_desconocido_usa_el_de_defecto(self):
        self.assertEqual(resolve_model(None), DEFAULT_MODEL)
        self.assertEqual(resolve_model('dall-e-3'), DEFAULT_MODEL)

    def test_serializer_traduce_el_id_viejo_y_rechaza_el_desconocido(self):
        serializer = AIImageGenerationCreateSerializer()
        self.assertEqual(serializer.validate_ai_model('gpt-image-1.5'), 'gpt-image-2.6-sunburst')
        self.assertEqual(serializer.validate_ai_model('gemini-nano-banana-3'), 'gemini-nano-banana-3')
        with self.assertRaises(Exception):
            serializer.validate_ai_model('dall-e-3')

    @override_settings(OPENAI_API_KEY='test', GEMINI_API_KEY='test')
    def test_cada_modelo_va_a_su_proveedor(self):
        self.assertEqual(type(_get_generator('gpt-image-2.6-flare')).__name__, 'OpenAIImageGenerator')
        gen = _get_generator('gemini-3-pro-image')
        self.assertEqual(type(gen).__name__, 'GeminiImageGenerator')
        self.assertEqual(gen.model, 'gemini-3-pro-image')


@override_settings(OPENAI_API_KEY='test')
class TransparenciaOpenAITests(SimpleTestCase):
    def _response(self, payload=b'img'):
        return MagicMock(data=[MagicMock(b64_json=base64.b64encode(payload).decode())])

    def _generate(self, tmp_path, edit_side_effect):
        gen = OpenAIImageGenerator('gpt-image-2.6-sunburst')
        gen.client = MagicMock()
        gen.client.images.edit.side_effect = edit_side_effect
        return gen, gen.generate_professional_menu_image(tmp_path, transparent_background=True)

    def _tmp_image(self):
        import tempfile
        f = tempfile.NamedTemporaryFile(suffix='.png', delete=False)
        f.write(b'fake')
        f.close()
        return f.name

    def test_pide_fondo_transparente_nativo(self):
        gen, result = self._generate(self._tmp_image(), [self._response(b'ok')])
        self.assertEqual(result['image_data'], b'ok')
        self.assertEqual(gen.client.images.edit.call_args.kwargs['background'], 'transparent')

    def test_si_rechaza_transparencia_reintenta_y_recorta_con_rembg(self):
        error = BadRequestError(
            "background 'transparent' is not supported",
            response=httpx.Response(400, request=httpx.Request('POST', 'https://x')),
            body=None,
        )
        with patch.object(OpenAIImageGenerator, '_remove_background', return_value=b'recortada') as rm:
            gen, result = self._generate(self._tmp_image(), [error, self._response(b'con-fondo')])
        self.assertEqual(result['image_data'], b'recortada')
        rm.assert_called_once_with(b'con-fondo')
        backgrounds = [c.kwargs['background'] for c in gen.client.images.edit.call_args_list]
        self.assertEqual(backgrounds, ['transparent', 'auto'])

from urllib.parse import urlsplit

from rest_framework import serializers

# El servidor hace un POST a la dirección que manda el navegador: solo se
# aceptan los servicios de push reales, para que nadie lo apunte a otro lado.
PUSH_HOSTS = {"fcm.googleapis.com", "web.push.apple.com", "updates.push.services.mozilla.com"}
PUSH_HOST_SUFFIXES = (".push.apple.com", ".notify.windows.com")


class SubscriptionKeysSerializer(serializers.Serializer):
    p256dh = serializers.RegexField(r"^[\w-]+=*$", max_length=200)
    auth = serializers.RegexField(r"^[\w-]+=*$", max_length=100)


class SubscriptionSerializer(serializers.Serializer):
    endpoint = serializers.URLField(max_length=1000)
    keys = SubscriptionKeysSerializer()

    def validate_endpoint(self, value):
        url = urlsplit(value)
        host = url.hostname or ""
        known = host in PUSH_HOSTS or host.endswith(PUSH_HOST_SUFFIXES)
        if url.scheme != "https" or url.netloc != host or not known:
            raise serializers.ValidationError("Servicio de avisos no reconocido.")
        return value


class EndpointSerializer(serializers.Serializer):
    endpoint = serializers.CharField(max_length=1000)


class TestSerializer(EndpointSerializer):
    # La espera sirve para bloquear el celular y ver si el aviso lo despierta.
    delay_minutes = serializers.ChoiceField(choices=[0, 1, 20], default=0)


class TableCallSerializer(serializers.Serializer):
    table_number = serializers.IntegerField(min_value=0)
    floor = serializers.IntegerField(min_value=0, max_value=100, default=2)


class CancelSerializer(serializers.Serializer):
    cancel_key = serializers.UUIDField()

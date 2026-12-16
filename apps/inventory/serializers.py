from datetime import datetime, time

from django.utils import timezone
from rest_framework import serializers
from apps.business.models import Business
from .models import UnitOfMeasure, RawMaterial, Recipe, PurchaseOrder, PurchaseOrderItem


class UnitOfMeasureSerializer(serializers.ModelSerializer):
    """Serializer para unidades de medida"""

    class Meta:
        model = UnitOfMeasure
        fields = ["id", "name", "abbreviation"]


class RawMaterialSerializer(serializers.ModelSerializer):
    """Serializer para materia prima"""

    unit = UnitOfMeasureSerializer(read_only=True)
    unit_id = serializers.PrimaryKeyRelatedField(
        queryset=UnitOfMeasure.objects.all(),
        source="unit",
        write_only=True,
    )
    business = serializers.PrimaryKeyRelatedField(
        queryset=Business.objects.all(), required=False
    )
    business_name = serializers.CharField(source="business.name", read_only=True)
    stock_status = serializers.CharField(read_only=True)
    is_low_stock = serializers.BooleanField(read_only=True)

    class Meta:
        model = RawMaterial
        fields = [
            "id",
            "name",
            "business",
            "business_name",
            "unit",
            "unit_id",
            "current_stock",
            "minimum_stock",
            "cost_per_unit",
            "supplier",
            "is_active",
            "stock_status",
            "is_low_stock",
            "created_at",
            "updated_at",
        ]


class RawMaterialListSerializer(serializers.ModelSerializer):
    """Serializer simplificado para listados"""

    unit_id = serializers.IntegerField(source="unit.id", read_only=True)
    unit_abbreviation = serializers.CharField(source="unit.abbreviation", read_only=True)
    business_name = serializers.CharField(source="business.name", read_only=True)
    stock_status = serializers.CharField(read_only=True)

    class Meta:
        model = RawMaterial
        fields = [
            "id",
            "name",
            "business",
            "business_name",
            "unit_id",
            "unit_abbreviation",
            "current_stock",
            "minimum_stock",
            "cost_per_unit",
            "supplier",
            "stock_status",
            "is_active",
        ]


class RecipeSerializer(serializers.ModelSerializer):
    """Serializer para ingredientes de receta"""

    raw_material = RawMaterialListSerializer(read_only=True)
    raw_material_id = serializers.PrimaryKeyRelatedField(
        queryset=RawMaterial.objects.all(),
        source="raw_material",
        write_only=True,
    )
    business_name = serializers.CharField(
        source="product_variant.product.business.name", read_only=True
    )
    cost = serializers.DecimalField(max_digits=10, decimal_places=2, read_only=True)

    class Meta:
        model = Recipe
        fields = [
            "id",
            "product_variant",
            "raw_material",
            "raw_material_id",
            "business_name",
            "quantity",
            "notes",
            "cost",
        ]


class RecipeDetailSerializer(serializers.ModelSerializer):
    """Serializer detallado para recetas"""

    raw_material_name = serializers.CharField(source="raw_material.name", read_only=True)
    unit = serializers.CharField(source="raw_material.unit.abbreviation", read_only=True)
    cost_per_unit = serializers.DecimalField(
        source="raw_material.cost_per_unit",
        max_digits=10,
        decimal_places=2,
        read_only=True,
    )
    cost = serializers.DecimalField(max_digits=10, decimal_places=2, read_only=True)

    class Meta:
        model = Recipe
        fields = [
            "id",
            "raw_material_name",
            "quantity",
            "unit",
            "cost_per_unit",
            "cost",
            "notes",
        ]


# ============= PURCHASE ORDER SERIALIZERS =============


class PurchaseOrderItemSerializer(serializers.ModelSerializer):
    """Serializer para items de orden de compra"""

    raw_material_name = serializers.CharField(source="raw_material.name", read_only=True)
    raw_material_supplier = serializers.CharField(source="raw_material.supplier", read_only=True)
    unit_abbreviation = serializers.CharField(source="raw_material.unit.abbreviation", read_only=True)
    estimated_subtotal = serializers.DecimalField(max_digits=12, decimal_places=2, read_only=True)
    actual_subtotal = serializers.DecimalField(max_digits=12, decimal_places=2, read_only=True)

    class Meta:
        model = PurchaseOrderItem
        fields = [
            "id",
            "raw_material",
            "raw_material_name",
            "raw_material_supplier",
            "unit_abbreviation",
            "quantity_needed",
            "quantity_purchased",
            "estimated_unit_price",
            "actual_unit_price",
            "estimated_subtotal",
            "actual_subtotal",
            "supplier",
            "notes",
            "is_purchased",
            "lote",
            "fecha_vencimiento",
            "registro_invima",
            "temperatura_recepcion",
            "empaque_ok",
            "aceptado",
            "recibido_por",
            "recibido_en",
            "observaciones_recepcion",
            "comprado_en",
            "comprado_en_estimado",
        ]
        read_only_fields = ["id", "recibido_en", "comprado_en", "comprado_en_estimado"]


class PurchaseOrderItemCreateSerializer(serializers.ModelSerializer):
    """Serializer para crear items de orden de compra"""

    class Meta:
        model = PurchaseOrderItem
        fields = [
            "raw_material",
            "quantity_needed",
            "estimated_unit_price",
            "supplier",
            "notes",
        ]


class PurchaseOrderSerializer(serializers.ModelSerializer):
    """Serializer para órdenes de compra"""

    items = PurchaseOrderItemSerializer(many=True, read_only=True)
    created_by_name = serializers.CharField(source="created_by.get_full_name", read_only=True)
    status_display = serializers.CharField(source="get_status_display", read_only=True)
    business_name = serializers.CharField(source="business.name", read_only=True)
    items_count = serializers.SerializerMethodField()

    class Meta:
        model = PurchaseOrder
        fields = [
            "id",
            "order_number",
            "business",
            "business_name",
            "status",
            "status_display",
            "created_by",
            "created_by_name",
            "notes",
            "estimated_total",
            "actual_total",
            "purchased_at",
            "created_at",
            "items",
            "items_count",
        ]
        read_only_fields = ["id", "order_number", "estimated_total", "actual_total", "created_at"]

    def get_items_count(self, obj):
        # Usa el annotate si está disponible, sino cuenta manualmente
        if hasattr(obj, '_items_count'):
            return obj._items_count
        return obj.items.count()


class PurchaseOrderCreateSerializer(serializers.ModelSerializer):
    """Serializer para crear órdenes de compra"""

    items = PurchaseOrderItemCreateSerializer(many=True, write_only=True)
    business = serializers.PrimaryKeyRelatedField(
        queryset=Business.objects.all(), required=False
    )

    class Meta:
        model = PurchaseOrder
        fields = ["business", "notes", "items"]

    def create(self, validated_data):
        items_data = validated_data.pop("items")
        user = self.context["request"].user
        # Compatibilidad: si no se especifica negocio, usar el principal.
        business = validated_data.get("business") or Business.get_main()
        if business is None:
            raise serializers.ValidationError(
                {"business": "No hay negocio principal configurado; especifica business."}
            )
        validated_data["business"] = business

        order = PurchaseOrder.objects.create(
            created_by=user,
            **validated_data
        )

        for item_data in items_data:
            PurchaseOrderItem.objects.create(purchase_order=order, **item_data)

        order.calculate_totals()
        return order


class PurchaseOrderItemUpdateSerializer(serializers.Serializer):
    """Serializer para marcar un item como comprado"""

    quantity_purchased = serializers.DecimalField(max_digits=10, decimal_places=2)
    actual_unit_price = serializers.DecimalField(max_digits=10, decimal_places=2)
    supplier = serializers.CharField(required=False, allow_blank=True)


class PurchaseOrderItemReceptionSerializer(serializers.ModelSerializer):
    """Lo que se revisa al recibir un insumo (planilla de recepción de Sanidad)."""

    class Meta:
        model = PurchaseOrderItem
        fields = [
            "lote",
            "fecha_vencimiento",
            "registro_invima",
            "temperatura_recepcion",
            "empaque_ok",
            "aceptado",
            "recibido_por",
            "observaciones_recepcion",
            "fecha_compra",
        ]

    # El admin confirma o corrige el día de una compra con fecha estimada. Es
    # un día (hora de Colombia), no un instante: hoy queda en este momento y un
    # día pasado, al mediodía de ese día.
    fecha_compra = serializers.DateField(write_only=True, required=False)

    def validate_fecha_compra(self, valor):
        if valor > timezone.localdate():
            raise serializers.ValidationError("No puede ser una fecha futura.")
        return valor

    def update(self, instance, validated_data):
        dia = validated_data.pop("fecha_compra", None)
        if dia is not None:
            if dia == timezone.localdate():
                instance.comprado_en = timezone.now()
            else:
                instance.comprado_en = timezone.make_aware(datetime.combine(dia, time(12)))
            instance.comprado_en_estimado = False
        return super().update(instance, validated_data)


class GenerateShoppingListSerializer(serializers.Serializer):
    """Serializer para generar lista de compras desde stock bajo"""

    include_zero_stock = serializers.BooleanField(default=True)
    multiplier = serializers.DecimalField(max_digits=5, decimal_places=2, default=1)

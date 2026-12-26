"""Pruebas del total historico y el acumulado del panel.

Lo que no se puede romper: que cuadre con el criterio del panel (pagado y sin
cancelar), que los meses sin ventas no corten el acumulado y que el filtro por
negocio no mezcle ventas.
"""

from decimal import Decimal

from dateutil.relativedelta import relativedelta
from django.test import TestCase
from django.utils import timezone

from apps.accounts.models import User
from apps.business.models import Business
from apps.orders.models import Order, OrderItem
from apps.products.models import Category, Product, ProductVariant

URL = "/api/v1/analytics/financial/totals/"


class TotalsTests(TestCase):

    def setUp(self):
        self.client.force_login(User.objects.create_user(
            username="admin", password="x", role=User.Role.ADMIN))
        self.drinks, _ = Business.objects.get_or_create(
            slug="frostbyte", defaults={"name": "Frostbyte"})
        self.food, _ = Business.objects.get_or_create(
            slug="frostbyte-food", defaults={"name": "Frostbyte Food"})
        self.granizado = self._variant("granizado-t", self.drinks, "8000")
        self.salchipapa = self._variant("salchipapa-t", self.food, "15000")

        # Mes en curso y dos meses atras; el del medio queda sin ventas.
        self.now = timezone.localtime()
        self.old = self.now.replace(day=1, hour=12) - relativedelta(months=2)

    def _variant(self, slug, business, price):
        category = Category.objects.create(name=slug, slug=slug, business=business)
        product = Product.objects.create(
            name=slug, slug=slug, category=category, business=business)
        return ProductVariant.objects.create(product=product, name="Único", price=Decimal(price))

    def _order(self, when, items, paid=True, status=Order.Status.DELIVERED, discount="0"):
        order = Order.objects.create(
            customer_name="Cliente", status=status, is_paid=paid, discount=Decimal(discount))
        for variant, quantity in items:
            OrderItem.objects.create(
                order=order, product_variant=variant, business=variant.product.business,
                quantity=quantity, unit_price=variant.price,
                subtotal=variant.price * quantity, is_paid=paid)
        Order.objects.filter(pk=order.pk).update(
            created_at=when, is_paid=paid, status=status, discount=Decimal(discount))

    def test_solo_admin(self):
        self.client.force_login(User.objects.create_user(username="mesero", password="x"))
        self.assertEqual(self.client.get(URL).status_code, 403)

    def test_sin_ventas(self):
        data = self.client.get(URL).json()
        self.assertIsNone(data["since"])
        self.assertEqual(data["totals"], {"orders": 0, "units": 0, "revenue": 0})
        self.assertEqual(data["data"], [])

    def test_total_y_acumulado(self):
        self._order(self.old, [(self.granizado, 2)])
        self._order(self.now, [(self.granizado, 1), (self.salchipapa, 1)], discount="3000")
        self._order(self.now, [(self.granizado, 9)], paid=False)
        self._order(self.now, [(self.granizado, 9)], status=Order.Status.CANCELLED)

        data = self.client.get(URL).json()
        self.assertEqual(data["since"], self.old.date().isoformat())
        self.assertEqual(data["totals"], {"orders": 2, "units": 4, "revenue": 36000})
        self.assertEqual([m["orders"] for m in data["data"]], [1, 0, 1])
        self.assertEqual([m["accumulated_orders"] for m in data["data"]], [1, 1, 2])
        self.assertEqual([m["accumulated_units"] for m in data["data"]], [2, 2, 4])
        self.assertEqual([m["accumulated_revenue"] for m in data["data"]], [16000, 16000, 36000])

    def test_por_negocio(self):
        self._order(self.old, [(self.granizado, 2)])
        self._order(self.now, [(self.granizado, 1), (self.salchipapa, 3)])

        food = self.client.get(URL, {"business": "frostbyte-food"}).json()
        self.assertEqual(food["totals"], {"orders": 1, "units": 3, "revenue": 45000})
        self.assertEqual(food["since"], self.now.date().isoformat())

    def test_el_mes_es_el_de_colombia(self):
        """Las 11 p. m. del ultimo dia del mes ya es el mes siguiente en UTC."""
        first = self.now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        self._order(first - relativedelta(hours=1), [(self.granizado, 1)])
        data = self.client.get(URL).json()["data"]
        self.assertEqual([m["orders"] for m in data], [1, 0])
        self.assertEqual([m["revenue"] for m in data], [8000, 0])
